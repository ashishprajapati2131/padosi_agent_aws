"""Admin → WhatsApp → Bot Flows: build keyword flows (messages, buttons, questions, conditions) without
code. Super Admin only (not in registry.ROUTE_PERMISSIONS). The coded flows are not editable here."""

import csv
import re

from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.wa_agent_bot.models import BotFlow, BotFlowResponse, BotFlowStep
from apps.wa_agent_bot.services import custom_flows
from apps.wa_agent_bot.services.liafi_flow import LANGUAGES

MAX_OPTIONS = 10


def _log(request, action, flow, details=""):
    try:
        AdminActivityLog.log(
            action, "BotFlow", flow.pk, details=details[:500], request=request
        )
    except Exception:
        pass


def _clean_key(value):
    return re.sub(r"[^a-z0-9_]", "_", (value or "").strip().lower())[:40].strip("_")


def _clean_keywords(value):
    words = [re.sub(r"\s+", " ", w.strip().lower()) for w in (value or "").split(",")]
    return ", ".join(dict.fromkeys(w for w in words if w))[:300]


@require_http_methods(["GET", "POST"])
def flows_list(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    if request.method == "POST":
        name = (request.POST.get("name") or "").strip()[:120]
        if not name:
            messages.error(request, "Give the flow a name.")
            return redirect("admin_wa_flows")
        flow = BotFlow.objects.create(
            name=name,
            keywords=_clean_keywords(request.POST.get("keywords")),
            start_step="start",
        )
        BotFlowStep.objects.create(flow=flow, key="start", position=1, text="Hello! 👋")
        _log(request, "create_bot_flow", flow, name)
        messages.success(
            request, f'Flow "{name}" created. Add its steps, then switch it on.'
        )
        return redirect("admin_wa_flow_edit", flow_id=flow.pk)
    flows = list(BotFlow.objects.all())
    for flow in flows:
        flow.step_count = flow.steps.count()
        flow.response_count = flow.responses.count()
    return render(request, "admin/whatsapp/flows.html", {"flows": flows})


def _step_from_post(step, post):
    """Fill a step from its form; returns an error message or ''."""
    step.kind = (
        post.get("kind")
        if post.get("kind") in dict(BotFlowStep.KINDS)
        else BotFlowStep.MESSAGE
    )
    step.text = (post.get("text") or "").strip()[:4000]
    step.translations = {
        code: post.get(f"text_{code}", "").strip()[:4000]
        for code, _ in LANGUAGES
        if code != "en" and post.get(f"text_{code}", "").strip()
    }
    image = (post.get("image_url") or "").strip()
    if image and not image.startswith("https://"):
        return "The picture link must start with https://"
    step.image_url = image[:500]
    step.options = [
        {
            "label": post.get(f"opt_label_{i}", "").strip()[:24],
            "next": _clean_key(post.get(f"opt_next_{i}")),
            **(
                {"link": post.get(f"opt_link_{i}", "").strip()[:500]}
                if post.get(f"opt_link_{i}", "").strip()
                else {}
            ),
        }
        for i in range(MAX_OPTIONS)
        if post.get(f"opt_label_{i}", "").strip()
    ]
    step.save_as = _clean_key(post.get("save_as"))
    step.validation = (
        post.get("validation")
        if post.get("validation") in custom_flows.VALIDATIONS
        else "text"
    )
    step.next_step = _clean_key(post.get("next_step"))
    step.condition = {
        "var": _clean_key(post.get("cond_var")),
        "op": post.get("cond_op")
        if post.get("cond_op") in custom_flows.OPERATORS
        else "equals",
        "value": (post.get("cond_value") or "").strip()[:200],
        "then": _clean_key(post.get("cond_then")),
        "else": _clean_key(post.get("cond_else")),
    }
    return ""


@require_http_methods(["GET", "POST"])
def flow_edit(request, flow_id):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    flow = BotFlow.objects.filter(pk=flow_id).first()
    if flow is None:
        raise Http404("Flow not found")
    if request.method == "POST":
        action = request.POST.get("action")
        anchor = ""
        if action == "save_flow":
            flow.name = (request.POST.get("name") or flow.name).strip()[:120]
            flow.keywords = _clean_keywords(request.POST.get("keywords"))
            flow.start_step = _clean_key(request.POST.get("start_step"))
            flow.save()
            messages.success(request, "Flow settings saved.")
        elif action == "add_step":
            key = _clean_key(request.POST.get("key"))
            if not key:
                messages.error(
                    request, "Give the step a short name (letters, numbers, _)."
                )
            elif flow.steps.filter(key=key).exists():
                messages.error(request, f'There is already a step "{key}".')
            else:
                position = (
                    flow.steps.order_by("-position")
                    .values_list("position", flat=True)
                    .first()
                    or 0
                ) + 1
                kind = (
                    request.POST.get("kind")
                    if request.POST.get("kind") in dict(BotFlowStep.KINDS)
                    else "message"
                )
                BotFlowStep.objects.create(
                    flow=flow, key=key, kind=kind, position=position
                )
                messages.success(request, f'Step "{key}" added. Fill it in below.')
                anchor = f"#step-{key}"
        elif action == "save_step":
            step = flow.steps.filter(pk=request.POST.get("step_id")).first()
            if step:
                error = _step_from_post(step, request.POST)
                if error:
                    messages.error(request, f'Step "{step.key}": {error}')
                else:
                    step.save()
                    messages.success(request, f'Step "{step.key}" saved.')
                anchor = f"#step-{step.key}"
        elif action == "delete_step":
            step = flow.steps.filter(pk=request.POST.get("step_id")).first()
            if step:
                step.delete()
                messages.success(request, f'Step "{step.key}" deleted.')
        elif action == "toggle":
            if flow.is_active:
                flow.is_active = False
            else:
                issues = custom_flows.problems(flow)
                if issues:
                    messages.error(request, "Fix these first: " + " ".join(issues))
                flow.is_active = not issues
            flow.save(update_fields=["is_active", "updated_at"])
            if flow.is_active:
                messages.success(
                    request, "Flow is ON: its keywords now start it on WhatsApp."
                )
        elif action == "duplicate":
            copy = BotFlow.objects.create(
                name=f"{flow.name} (copy)"[:120],
                keywords="",
                start_step=flow.start_step,
            )
            for step in flow.steps.all():
                step.pk, step.flow = None, copy
                step.save()
            messages.success(
                request, "Copied. The copy is OFF and has no keywords yet."
            )
            _log(request, "copy_bot_flow", copy, flow.name)
            return redirect("admin_wa_flow_edit", flow_id=copy.pk)
        elif action == "delete_flow":
            if request.POST.get("confirm_name", "").strip() != flow.name:
                messages.error(
                    request, "Not deleted: type the flow name exactly to confirm."
                )
            else:
                _log(request, "delete_bot_flow", flow, flow.name)
                flow.delete()
                messages.success(
                    request, f'Flow "{flow.name}" deleted with its answers.'
                )
                return redirect("admin_wa_flows")
        if (
            action in ("save_flow", "save_step", "add_step", "delete_step")
            and flow.is_active
        ):
            issues = custom_flows.problems(flow)
            if issues:  # a live flow must stay runnable
                flow.is_active = False
                flow.save(update_fields=["is_active"])
                messages.warning(
                    request,
                    "The flow was switched OFF until these are fixed: "
                    + " ".join(issues),
                )
        _log(request, f"edit_bot_flow:{action}", flow)
        return redirect(request.path + anchor)

    steps = list(flow.steps.all())
    for step in steps:
        step.option_rows = (step.options or []) + [{}] * (
            MAX_OPTIONS - len(step.options or [])
        )
        step.translation_rows = [
            (code, label, (step.translations or {}).get(code, ""))
            for code, label in LANGUAGES
            if code != "en"
        ]
    return render(
        request,
        "admin/whatsapp/flow_edit.html",
        {
            "flow": flow,
            "steps": steps,
            "keys": [s.key for s in steps],
            "problems": custom_flows.problems(flow),
            "kinds": BotFlowStep.KINDS,
            "operators": custom_flows.OPERATORS.items(),
            "validations": custom_flows.VALIDATIONS.items(),
            "response_count": flow.responses.count(),
        },
    )


def flow_responses(request, flow_id):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    flow = BotFlow.objects.filter(pk=flow_id).first()
    if flow is None:
        raise Http404("Flow not found")
    responses = list(BotFlowResponse.objects.filter(flow=flow))
    columns = list(dict.fromkeys(k for r in responses for k in (r.answers or {})))
    if request.GET.get("csv"):
        out = HttpResponse(content_type="text/csv; charset=utf-8")
        out["Content-Disposition"] = (
            f'attachment; filename="flow_{flow.pk}_answers.csv"'
        )
        writer = csv.writer(out)
        writer.writerow(["Phone", "Completed", "Updated"] + columns)
        for r in responses:
            # A leading = + - @ would run as a formula in Excel.
            row = [str((r.answers or {}).get(c, "")) for c in columns]
            writer.writerow(
                [
                    r.phone_number,
                    "yes" if r.completed else "no",
                    f"{r.updated_at:%Y-%m-%d %H:%M}",
                ]
                + ["'" + v if v[:1] in "=+-@" else v for v in row]
            )
        return out
    for r in responses:
        r.values = [(r.answers or {}).get(c, "") for c in columns]
    return render(
        request,
        "admin/whatsapp/flow_responses.html",
        {"flow": flow, "responses": responses, "columns": columns},
    )
