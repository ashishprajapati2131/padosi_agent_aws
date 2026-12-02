"""Admin-built WhatsApp flows (Admin → WhatsApp → Bot Flows).

A message that is exactly one of an active flow's keywords starts it. While it runs, the person's
replies go to it; the bot's own commands (LIAFI, register, cancel, restart, back…) always leave it, so
the coded flows (registration, LIAFI) keep working as before. Progress lives in
session_context["custom_flow"], apart from LIAFI's keys, and each person's answers in BotFlowResponse.
"""

import re

from ..models import BotFlow, BotFlowResponse, BotFlowStep
from .message_sender import with_choices
from .validators import validate_email, validate_mobile

CTX = "custom_flow"
MAX_HOPS = 25  # steps run for one message; stops a condition loop
KEYCAP = "️⃣"
OPERATORS = {
    "equals": "is",
    "not_equals": "is not",
    "contains": "contains",
    "not_contains": "does not contain",
    "empty": "is empty",
    "not_empty": "is not empty",
    "greater": "is more than",
    "less": "is less than",
}
VALIDATIONS = {
    "text": "Any text",
    "email": "Email address",
    "phone": "Mobile number",
    "number": "Number",
}
INVALID = {
    "email": "❌ That doesn't look like an email address. Please try again.",
    "phone": "❌ Please send a 10-digit mobile number.",
    "number": "❌ Please send a number.",
    "text": "❌ Please type your answer.",
}
DONE_TEXT = "✅ Thank you!"  # reply when a flow ends without its own closing message
KEY_PATTERN = re.compile(r"^[a-z0-9_]{1,40}$")


def reserved_keywords():
    """Words the coded bot answers; a flow may not use them as keywords."""
    from .state_machine import (
        BACK_KEYWORDS,
        CANCEL_KEYWORDS,
        REGISTER_KEYWORDS,
        RESTART_KEYWORDS,
    )

    return (
        set(REGISTER_KEYWORDS)
        | set(CANCEL_KEYWORDS)
        | set(BACK_KEYWORDS)
        | set(RESTART_KEYWORDS)
        | {"liafi", "hi", "hello", "hey", "menu", "help", "login"}
        | set(_liafi_words())
    )


def _liafi_words():
    from .liafi_flow import start_keywords

    return start_keywords()


def _normal(text):
    return re.sub(r"\s+", " ", (text or "").strip().lower())


# ── Running a flow ──────────────────────────────────────────────────────


def handle(session, text, text_lower):
    """The flow's reply, or None when the message is not for a custom flow."""
    from . import liafi_flow

    context = (
        session.session_context if isinstance(session.session_context, dict) else {}
    )
    ctx = context.get(CTX) if isinstance(context.get(CTX), dict) else None
    if _normal(text_lower) in reserved_keywords() or liafi_flow.is_liafi_command(
        text_lower
    ):
        if ctx:
            _leave(session)
        return None
    if ctx:
        flow = BotFlow.objects.filter(pk=ctx.get("id"), is_active=True).first()
        if flow:
            return _answer(session, flow, ctx, text)
        _leave(session)  # switched off or deleted while the person was in it
    flow = flow_for(text_lower)
    return _start(session, flow) if flow else None


def flow_for(text):
    message = _normal(text)
    if not message:
        return None
    for flow in BotFlow.objects.filter(is_active=True):
        if message in flow.keyword_list():
            return flow
    return None


def _start(session, flow):
    BotFlowResponse.objects.update_or_create(
        flow=flow,
        phone_number=session.phone_number,
        defaults={"answers": {}, "completed": False},
    )
    return _run(session, flow, flow.start_step, {}, [])


def _lang(session):
    data = (
        session.registration_data if isinstance(session.registration_data, dict) else {}
    )
    return (data.get("liafi") or {}).get("language") or "en"


def _render(step, values, session):
    text = (step.translations or {}).get(_lang(session)) or step.text or ""
    for name, value in {**values, "phone": session.phone_number}.items():
        text = text.replace("{" + name + "}", str(value))
    return text.strip()


def _check(condition, values):
    value = str(values.get(condition.get("var", ""), "")).strip()
    target = str(condition.get("value", "")).strip()
    op = condition.get("op", "equals")
    if op in ("greater", "less"):
        try:
            a, b = float(value), float(target)
        except ValueError:
            return False
        return a > b if op == "greater" else a < b
    found = target.lower() in value.lower()
    return {
        "equals": value.lower() == target.lower(),
        "not_equals": value.lower() != target.lower(),
        "contains": found,
        "not_contains": not found,
        "empty": not value,
        "not_empty": bool(value),
    }.get(op, False)


def _run(session, flow, key, values, parts):
    """Run from step `key` until something needs an answer (buttons or a question) or the flow ends."""
    steps = {step.key: step for step in flow.steps.all()}
    for _ in range(MAX_HOPS):
        step = steps.get(key)
        if step is None:
            break
        if step.kind == BotFlowStep.CONDITION:
            key = (step.condition or {}).get(
                "then" if _check(step.condition or {}, values) else "else", ""
            )
            continue
        text = _render(step, values, session)
        if step.kind == BotFlowStep.QUESTION:
            _save(session, flow, key, values)
            return "\n\n".join(parts + [text])
        options = [o for o in (step.options or []) if o.get("label")]
        if options:
            _save(session, flow, key, values)
            menu = "\n".join(
                f"{i}{KEYCAP} {o['label']}" if i < 10 else f"{i}. {o['label']}"
                for i, o in enumerate(options, 1)
            )
            full = "\n\n".join(parts + [text, menu, f"👉 Reply 1-{len(options)}"])
            image = step.image_url if len(options) <= 3 else None
            return with_choices(
                full,
                [(f"flowopt:{i}", o["label"]) for i, o in enumerate(options, 1)],
                "Choose",
                image=image or None,
            )
        if text:
            parts.append(text)
        key = step.next_step
    _finish(session, flow, values)
    # Ended without a closing message: still answer, or the normal bot would reply instead.
    return "\n\n".join(parts) or DONE_TEXT


def _answer(session, flow, ctx, text):
    values = dict(ctx.get("vars") or {})
    step = flow.steps.filter(key=ctx.get("step")).first()
    if step is None:
        _leave(session)
        return None
    if step.kind == BotFlowStep.QUESTION:
        rule = step.validation or "text"
        value = (text or "").strip()
        if rule == "email":
            ok, value = validate_email(value)
        elif rule == "phone":
            ok, value = validate_mobile(value)
        elif rule == "number":
            ok = bool(re.fullmatch(r"-?\d+(\.\d+)?", value))
        else:
            ok = bool(value)
        if not ok:
            return (
                INVALID.get(rule, INVALID["text"])
                + "\n\n"
                + _render(step, values, session)
            )
        values[step.save_as or step.key] = value[:500]
        return _run(session, flow, step.next_step, values, [])

    options = [o for o in (step.options or []) if o.get("label")]
    reply = (text or "").strip()
    picked = None
    number = reply.split(":", 1)[1] if reply.lower().startswith("flowopt:") else reply
    if number.isdigit() and 1 <= int(number) <= len(options):
        picked = options[int(number) - 1]
    else:
        picked = next(
            (o for o in options if o["label"].strip().lower() == reply.lower()), None
        )
    if picked is None:  # not one of the choices: show them again
        return _run(session, flow, step.key, values, [])
    values[step.save_as or step.key] = picked["label"]
    parts = [picked["link"].strip()] if (picked.get("link") or "").strip() else []
    return _run(session, flow, picked.get("next", ""), values, parts)


def _save(session, flow, key, values):
    context = dict(session.session_context or {})
    context[CTX] = {"id": flow.pk, "step": key, "vars": values}
    session.session_context = context
    session.save(update_fields=["session_context"])
    BotFlowResponse.objects.update_or_create(
        flow=flow, phone_number=session.phone_number, defaults={"answers": values}
    )


def _finish(session, flow, values):
    BotFlowResponse.objects.update_or_create(
        flow=flow,
        phone_number=session.phone_number,
        defaults={"answers": values, "completed": True},
    )
    _leave(session)


def _leave(session):
    context = dict(session.session_context or {})
    if context.pop(CTX, None) is not None:
        session.session_context = context
        session.save(update_fields=["session_context"])


# ── Checks for the editor ───────────────────────────────────────────────


def problems(flow):
    """What stops a flow from working; it can only be switched on when this list is empty."""
    issues = []
    steps = list(flow.steps.all())
    keys = {step.key for step in steps}
    words = flow.keyword_list()
    if not words:
        issues.append("Add at least one keyword.")
    taken = reserved_keywords() & set(words)
    if taken:
        issues.append(
            "These keywords belong to the existing bot: "
            + ", ".join(sorted(taken))
            + "."
        )
    for other in BotFlow.objects.filter(is_active=True).exclude(pk=flow.pk):
        shared = set(words) & set(other.keyword_list())
        if shared:
            issues.append(
                f'Keyword {", ".join(sorted(shared))} is already used by the flow "{other.name}".'
            )
    if not steps:
        issues.append("Add a first step.")
    elif flow.start_step not in keys:
        issues.append("Choose the step the flow starts with.")

    def target(where, key):
        if key and key not in keys:
            issues.append(f'{where} goes to "{key}", which is not a step.')

    for step in steps:
        where = f'Step "{step.key}"'
        if step.kind == BotFlowStep.CONDITION:
            cond = step.condition or {}
            if not cond.get("var"):
                issues.append(f"{where}: choose which answer to check.")
            target(where + " (if yes)", cond.get("then", ""))
            target(where + " (if no)", cond.get("else", ""))
            continue
        if not (step.text or "").strip():
            issues.append(f"{where}: add the message text.")
        options = [o for o in (step.options or []) if o.get("label")]
        if step.kind == BotFlowStep.QUESTION:
            target(where, step.next_step)
        elif options:
            if len(options) > 10:
                issues.append(f"{where}: at most 10 choices.")
            limit = 20 if len(options) <= 3 else 24
            for o in options:
                if len(o["label"]) > limit:
                    issues.append(
                        f'{where}: choice "{o["label"]}" is longer than {limit} characters.'
                    )
                target(f'{where}, choice "{o["label"]}"', o.get("next", ""))
        else:
            target(where, step.next_step)
    return issues
