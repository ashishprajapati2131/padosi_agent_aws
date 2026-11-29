"""
WhatsApp flow for the LIAFI General Council Meeting (Vijayawada).

An agent types LIAFI (or anything, while event mode is ON in Admin → WhatsApp & OpenWA Hub):
welcome offer → optional language → name, email, LIAFI branch code → the agent and a Razorpay
link are created (same path as the bot's plan step) → profile-reserved menu
(activate / app / contest group / contacts). After payment, payment_service sends the
"activated" message from here.

Progress lives in session.session_context["liafi_step"]; the agent row carries
registration_draft["liafi"] so the profile can be previewed before payment and the Hub can count it.
"""

import json
import logging
import os
import re

from ..models import WaBotSession
from .validators import validate_email, validate_fullname, validate_mobile
from .site_url import bot_site_url
from . import flow_switches

logger = logging.getLogger(__name__)

TRIGGER_KEYWORD = "liafi"
FIRST_GIFT_COUNT = 150
DRAW_EVERY = 15

# SiteSetting keys, edited in the Hub's LIAFI panel.
SETTING_GROUP_LINK = "liafi_group_link"
SETTING_SALES = "liafi_sales_number"
SETTING_SUPPORT = "liafi_support_number"
SETTING_APP_LINK = "liafi_app_link"
SETTING_REMINDER_ON = "liafi_reminder_enabled"
SETTING_REMINDER_HOURS = "liafi_reminder_hours"

DEFAULT_REMINDER_HOURS = 4
REMINDER_WINDOW = (9, 21)  # local hours: no reminder messages at night
REMINDER_MAX_AGE_DAYS = 7  # chats left longer ago than this are not chased
# Only people who chose to register are chased: in event mode anyone saying "hi" to this number
# (also the support line) lands on the welcome menu and must not get reminders.
REMINDER_STEPS = ("name", "email", "branch", "profile", "plan")
MAX_LIAFI_ACCOUNTS_PER_NUMBER = 3  # stops one phone from minting endless public profiles

# Furthest point reached, for the Hub funnel. "lang" is optional, so it counts as just started.
FUNNEL = [("Started", ("menu", "lang")), ("Name", ("name",)), ("Email", ("email",)),
          ("Branch code", ("branch",)), ("Profile + payment link", ("profile", "plan"))]
STEP_LABELS = {"menu": "Welcome menu", "lang": "Choosing language", "name": "Typing name",
               "email": "Typing email", "branch": "Typing branch code",
               "profile": "Has payment link, not paid", "plan": "Choosing plan"}

# PadosiAgent Sales / Support lines; the Hub panel overrides them.
DEFAULT_SALES = "+91 9898555837"
DEFAULT_SUPPORT = "+91 9898555437"

LANGUAGES = [
    ("en", "English"),
    ("hi", "हिंदी"),
    ("gu", "ગુજરાતી"),
    ("te", "తెలుగు"),
    ("ta", "தமிழ்"),
    ("kn", "ಕನ್ನಡ"),
    ("ml", "മലയാളം"),
    ("mr", "मराठी"),
]

with open(
    os.path.join(os.path.dirname(__file__), "liafi_i18n.json"), encoding="utf-8"
) as _f:
    TEXT = json.load(_f)

WELCOME = (
    "Hello {name}! 👋\n\n"
    "PadosiAgent warmly welcomes you to Vijayawada for the *LIAFI General Council Meeting*.\n\n"
    "🤝 LIAFI is fighting for your Rights.\n"
    "🚀 PadosiAgent empowers you with Digital Powers.\n\n"
    "In just 6 months, we have become the Digital Partner of *1,200+ Expert Insurance Agents*, "
    "helping them build relationships with *1,500+ new nearby customers*.\n\n"
    "Today, customers searching online for insurance services need experienced insurance professionals like YOU!\n"
    "It's time to become visible where your customers are searching.\n\n"
    "🎁 *SPECIAL EVENT OFFER*\n"
    "• Special Gift for the First 150 Expert Agents.\n"
    "• Exciting Lucky Draw after every 15 registrations!\n\n"
    "Let's get you started.\n\n"
    "1️⃣ 🚀 Register Now\n"
    "2️⃣ 🌐 Change Language\n"
    "3️⃣ 📞 Contact Us\n\n"
    "👉 Reply 1, 2 or 3"
)

LANGUAGE_MENU = (
    "Choose your preferred language to continue.\nPlease select your language. 👇\n\n"
    + "\n".join(f"{i}. {label}" for i, (_, label) in enumerate(LANGUAGES, 1))
    + "\n\n👉 Reply 1-8"
)


# ── Settings ────────────────────────────────────────────────────────────


def _setting(key):
    from apps.home.models.site_setting import SiteSetting

    return str(SiteSetting.get_value(key, "") or "").strip()


def event_mode_on():
    return flow_switches.is_on(flow_switches.LIAFI) and flow_switches.is_on(flow_switches.LIAFI_EVENT_MODE)


def app_link():
    """Hub override first, else the Android store link from Admin → App Version."""
    link = _setting(SETTING_APP_LINK)
    if link:
        return link
    from apps.admin_panel.models.app_version import AppVersion

    row = AppVersion.objects.filter(platform="android").exclude(store_url="").first()
    return row.store_url if row else ""


def contact_numbers():
    """(sales, support): the Hub value, else PadosiAgent's own lines."""
    return _setting(SETTING_SALES) or DEFAULT_SALES, _setting(SETTING_SUPPORT) or DEFAULT_SUPPORT


def get_settings():
    sales, support = contact_numbers()
    return {
        "group_link": _setting(SETTING_GROUP_LINK),
        "sales_number": _setting(SETTING_SALES),
        "support_number": _setting(SETTING_SUPPORT),
        "app_link_override": _setting(SETTING_APP_LINK),
        "app_link": app_link(),
        "sales_effective": sales,
        "support_effective": support,
    }


# ── Text helpers ────────────────────────────────────────────────────────


def _lang(session):
    lang = (session.registration_data or {}).get("liafi", {}).get("language", "en")
    return lang if lang in TEXT else "en"


def _t(lang, key):
    return TEXT.get(lang, TEXT["en"]).get(key) or TEXT["en"][key]


def _fill(text, **values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def _contacts(lang):
    sales, support = contact_numbers()
    return _fill(_t(lang, "contacts"), sales=sales or "—", support=support or "—")


def _profile_menu(lang, intro=""):
    labels = _t(lang, "profileButtons") + [_t(lang, "contactLabel"), _t(lang, "changePlanLabel")]
    menu = "\n".join(f"{i}️⃣ {label}" for i, label in enumerate(labels, 1))
    return (intro + "\n\n" if intro else "") + menu + "\n\n👉 1 / 2 / 3 / 4 / 5"


def _plans_by_price():
    """Plans from Admin → Plans & Pricing, highest first: the first is the LIAFI default."""
    from .payment_service import get_available_plans

    return sorted(get_available_plans().values(), key=lambda p: p["total"], reverse=True)


def _plan_menu(lang):
    lines = [f"{i}️⃣ *{p['name']}* — ₹{p['total']}" for i, p in enumerate(_plans_by_price(), 1)]
    return _t(lang, "choosePlan") + "\n\n" + "\n".join(lines)


def _activate_text(lang, data):
    """Payment link, preceded by the plan it is for."""
    text = _fill(_t(lang, "activate"), url=data.get("payment_link", ""))
    if data.get("plan_name"):
        text = _fill(_t(lang, "planLine"), plan=data["plan_name"], total=data.get("plan_total", "")) + "\n" + text
    return text


def _profile_url(agent):
    from .broadcast import profile_link

    return profile_link(agent, base=bot_site_url())


# ── Flow ────────────────────────────────────────────────────────────────


def wants_liafi(text_lower):
    if not flow_switches.is_on(flow_switches.LIAFI):
        return False
    # Whole word, so "LIAFI.", "LIAFI!" and "hi liafi" count but "liafix" doesn't.
    return re.search(r"\bliafi\b", text_lower) is not None


def is_liafi_command(text_lower):
    """The message is just the keyword ("LIAFI", "liafi!"). Used mid-conversation, where an answer
    may contain the word, e.g. a branch code "LIAFI-VJA-02" or an email "name.liafi@gmail.com"."""
    if not flow_switches.is_on(flow_switches.LIAFI):
        return False
    return re.fullmatch(r"\W*liafi\W*", text_lower) is not None


def start(session):
    session.state = WaBotSession.STATE_LIAFI
    session.registration_data = {"liafi": {"language": "en"}}
    session.session_context = {**(session.session_context or {}), "liafi_step": "menu"}
    session.save()
    return _fill(WELCOME, name="there")


def _set_step(session, step):
    session.session_context = {**(session.session_context or {}), "liafi_step": step}
    session.save()


def handle(session, text, text_lower):
    step = (session.session_context or {}).get("liafi_step", "menu")
    lang = _lang(session)
    data = session.registration_data or {}

    if step == "menu":
        if text_lower in ("1", "register", "register now"):
            _set_step(session, "name")
            return _t(lang, "regIntro") + "\n\n" + _t(lang, "askName")
        if text_lower in ("2", "language", "change language"):
            _set_step(session, "lang")
            return LANGUAGE_MENU
        if text_lower in ("3", "contact", "contact us"):
            return _contacts(lang) + "\n\n👉 1 / 2 / 3"
        return _fill(WELCOME, name="there")

    if step == "lang":
        codes = [code for code, _ in LANGUAGES]
        labels = {label.lower(): code for code, label in LANGUAGES}
        choice = (
            codes[int(text) - 1]
            if text.isdigit() and 1 <= int(text) <= len(codes)
            else labels.get(text_lower)
        )
        if not choice:
            return LANGUAGE_MENU
        data.setdefault("liafi", {})["language"] = choice
        session.registration_data = data
        session.session_context = {
            **(session.session_context or {}),
            "liafi_step": "name",
        }
        session.save()
        return _t(choice, "regIntro") + "\n\n" + _t(choice, "askName")

    if step == "name":
        ok, result = validate_fullname(text)
        if not ok:
            return f"❌ {result}\n\n" + _t(lang, "askName")
        data["fullname"] = result
        session.registration_data = data
        _set_step(session, "email")
        return _t(lang, "askEmail")

    if step == "email":
        ok, result = validate_email(text)
        if not ok:
            return _t(lang, "emailRetry")
        from apps.agents.models import Agent

        if (
            Agent.objects.filter(email=result)
            .exclude(pk=session.agent_id or 0)
            .exists()
        ):
            return _t(lang, "emailTaken")
        data["email"] = result
        session.registration_data = data
        _set_step(session, "branch")
        return _t(lang, "askBranch")

    if step == "branch":
        # Printable text only: it is stored on the agent and shown in the admin Hub.
        code = "".join(ch for ch in text if ch.isprintable()).strip()[:40]
        if not code:
            return _t(lang, "askBranch")
        data.setdefault("liafi", {})["branch_code"] = code
        ok, mobile = validate_mobile(session.phone_number)
        data["mobile"] = mobile if ok else ""
        if _too_many_accounts(session, data["mobile"]):
            return _t(lang, "limitReached") + "\n\n" + _contacts(lang)
        session.registration_data = data
        session.save()
        return _reserve_profile(session, lang)

    if step == "profile":
        return _handle_profile_menu(session, text_lower, lang)

    if step == "plan":
        plans = _plans_by_price()
        if not (text.isdigit() and 1 <= int(text) <= len(plans)):
            return _plan_menu(lang)
        return _make_payment_link(session, lang, plans[int(text) - 1]["key"])

    _set_step(session, "menu")
    return _fill(WELCOME, name="there")


def _too_many_accounts(session, mobile):
    from apps.agents.models import Agent

    if not mobile:
        return False
    # Read the JSON in Python: on MySQL a JSON lookup over legacy agents rows fails outright when
    # any row holds text that is not valid JSON.
    drafts = Agent.objects.filter(mobile=mobile).exclude(pk=session.agent_id or 0).values_list("registration_draft", flat=True)
    return sum(1 for d in drafts if isinstance(d, dict) and "liafi" in d) >= MAX_LIAFI_ACCOUNTS_PER_NUMBER


def liafi_agent_ids():
    """Agents created by the LIAFI flow, found through the bot's own sessions table (valid JSON),
    never through a JSON query on the legacy agents table."""
    return WaBotSession.objects.filter(registration_data__has_key="liafi", agent__isnull=False).values_list(
        "agent_id", flat=True
    )


def _reserve_profile(session, lang):
    """Create the agent + Razorpay link (pending payment) and send the profile-reserved message."""
    from .payment_service import create_plan_payment_link

    info = create_plan_payment_link(session, _plans_by_price()[0]["key"])
    if not info.get("success"):
        # Only failure mode is an email owned by another account: ask for a different one.
        _set_step(session, "email")
        return _t(lang, "emailTaken")

    agent = info["agent"]
    draft = (
        agent.registration_draft if isinstance(agent.registration_draft, dict) else {}
    )
    draft["liafi"] = {
        "branch_code": session.registration_data["liafi"].get("branch_code", ""),
        "language": lang,
    }
    agent.registration_draft = draft
    agent.save(update_fields=["registration_draft"])

    _set_step(session, "profile")
    intro = _fill(_t(lang, "profile"), name=agent.fullname, link=_profile_url(agent))
    return _profile_menu(lang, intro)


def _handle_profile_menu(session, text_lower, lang):
    data = session.registration_data or {}
    if text_lower == "1":
        return _profile_menu(lang, _activate_text(lang, data))
    if text_lower == "2":
        link = app_link()
        return _profile_menu(
            lang, _fill(_t(lang, "app"), url=link) if link else _contacts(lang)
        )
    if text_lower == "3":
        link = _setting(SETTING_GROUP_LINK)
        return _profile_menu(
            lang, _fill(_t(lang, "group"), url=link) if link else _contacts(lang)
        )
    if text_lower == "4":
        return _profile_menu(lang, _contacts(lang))
    if text_lower in ("5", "plan", "change plan", "change"):
        _set_step(session, "plan")
        return _plan_menu(lang)
    return _profile_menu(lang)


def _make_payment_link(session, lang, plan_key):
    """A fresh Razorpay link for the chosen plan; create_plan_payment_link retires the old one."""
    from .payment_service import create_plan_payment_link

    info = create_plan_payment_link(session, plan_key)
    _set_step(session, "profile")
    if not info.get("success"):
        return _profile_menu(lang, _contacts(lang))
    return _profile_menu(lang, _activate_text(lang, session.registration_data or {}))


def activated_message(session, agent):
    """Message 05, sent after the LIAFI agent's payment is captured; None for non-LIAFI sessions."""
    liafi = (session.registration_data or {}).get("liafi") if session else None
    if not liafi:
        return None
    lang = liafi.get("language") if liafi.get("language") in TEXT else "en"
    plan = (session.registration_data or {}).get("plan_name") or ""
    parts = [_fill(_t(lang, "activatedIntro"), name=agent.fullname, plan=plan)]
    steps = [
        ("activatedApp", app_link()),
        ("activatedGroup", _setting(SETTING_GROUP_LINK)),
    ]
    n = 0
    for key, url in steps:
        if url:
            n += 1
            parts.append(_fill(_t(lang, key), n=n, url=url))
    parts.append(_fill(_t(lang, "activatedShare"), n=n + 1, link=_profile_url(agent)))
    parts.append(_t(lang, "activatedOutro"))
    return "\n\n".join(parts)


def stats():
    """Counts for the Hub panel: registrations, paid, first-150 gifts and lucky-draw progress."""
    from apps.agents.models import Agent

    registered = Agent.objects.filter(pk__in=list(liafi_agent_ids()))
    total = registered.count()
    paid = registered.exclude(status__in=("incomplete", "pending_payment")).count()
    return {
        "registered": total,
        "paid": paid,
        "gifts_left": max(FIRST_GIFT_COUNT - total, 0),
        "draws_due": total // DRAW_EVERY,
        "to_next_draw": DRAW_EVERY - (total % DRAW_EVERY),
    }


# ── Drop-off reminders ──────────────────────────────────────────────────


def reminder_settings():
    from apps.home.models.site_setting import SiteSetting

    on = SiteSetting.get_value(SETTING_REMINDER_ON, True)
    if isinstance(on, str):
        on = on.strip().lower() in ("true", "1", "yes", "on")
    try:
        hours = int(SiteSetting.get_value(SETTING_REMINDER_HOURS, DEFAULT_REMINDER_HOURS))
    except (TypeError, ValueError):
        hours = DEFAULT_REMINDER_HOURS
    return {"enabled": bool(on), "hours": min(max(hours, 1), 72)}


def reminder_text(session):
    """The nudge for where this chat stopped: the same question or link again, in its language."""
    lang = _lang(session)
    step = (session.session_context or {}).get("liafi_step", "menu")
    data = session.registration_data or {}
    prompts = {
        "menu": _t(lang, "reminderMenu"),
        "lang": LANGUAGE_MENU,
        "name": _t(lang, "askName"),
        "email": _t(lang, "askEmail"),
        "branch": _t(lang, "askBranch"),
        "profile": _profile_menu(lang, _activate_text(lang, data)),
        "plan": _plan_menu(lang),
    }
    return _t(lang, "reminderIntro") + "\n\n" + prompts.get(step, prompts["menu"])


def send_due_reminders(now=None):
    """One reminder per step for LIAFI chats left unanswered for the configured hours.

    Runs from the background-jobs scheduler. Paid / registered numbers are never chased, nothing is
    sent at night, and a chat answered meanwhile is skipped (checked again under the row lock).
    """
    import datetime

    from django.db import transaction

    from apps.wa_agent_bot.views import is_wa_bot_enabled
    from .message_sender import send_text_message
    from . import webhook_trace

    settings = reminder_settings()
    now = now or datetime.datetime.now()
    if not settings["enabled"] or not is_wa_bot_enabled() or not flow_switches.is_on(flow_switches.LIAFI):
        return 0
    if not (REMINDER_WINDOW[0] <= now.hour < REMINDER_WINDOW[1]):
        return 0
    cutoff = now - datetime.timedelta(hours=settings["hours"])
    oldest = now - datetime.timedelta(days=REMINDER_MAX_AGE_DAYS)
    candidates = WaBotSession.objects.filter(
        state=WaBotSession.STATE_LIAFI, is_registered=False,
        last_message_at__lte=cutoff, last_message_at__gte=oldest,
    ).values_list("pk", flat=True)[:200]

    sent = 0
    for pk in candidates:
        with transaction.atomic():
            session = WaBotSession.objects.select_for_update().filter(pk=pk).first()
            if not session or session.state != WaBotSession.STATE_LIAFI or session.is_registered:
                continue
            if not session.last_message_at or session.last_message_at > cutoff:
                continue  # answered since the query
            context = dict(session.session_context or {})
            step = context.get("liafi_step", "menu")
            if step not in REMINDER_STEPS:
                continue
            previous = context.get("liafi_reminder") or {}
            if previous.get("step") == step:
                continue  # already nudged for this step
            context["liafi_reminder"] = {"step": step, "at": now.isoformat(timespec="minutes"),
                                         "count": int(previous.get("count") or 0) + 1}
            session.session_context = context
            session.save(update_fields=["session_context"])
            text = reminder_text(session)

        result = send_text_message(session.phone_number, text, category="liafi_reminder", session=session)
        if result.get("success"):
            sent += 1
            webhook_trace.record(webhook_trace.PROCESSED, f"Reminder sent (stopped at: {STEP_LABELS.get(step, step)})",
                                 session.phone_number)
        else:
            # Let the next run try again rather than marking the chat as reminded.
            WaBotSession.objects.filter(pk=pk).update(session_context={**context, "liafi_reminder": previous})
            logger.warning(f"[WA-Bot] LIAFI reminder failed: {result.get('error')}")
    if sent:
        logger.info(f"[WA-Bot] LIAFI reminders sent: {sent}")
    return sent


# ── Hub analytics ───────────────────────────────────────────────────────


def analytics(stuck_limit=50):
    """Funnel, stuck chats and plans bought, for Admin → WhatsApp & OpenWA Hub."""
    import datetime

    from django.db.models import Count, Sum

    from apps.agents.models import AgentSubscription

    sessions = list(
        WaBotSession.objects.filter(registration_data__has_key="liafi")
        .select_related("agent")
        .only("phone_number", "state", "is_registered", "registration_data", "session_context",
              "last_message_at", "agent__status")
    )
    step_rank = {step: i for i, (_, steps) in enumerate(FUNNEL) for step in steps}
    paid_rank = len(FUNNEL)

    def rank(s):
        if s.is_registered or s.state == WaBotSession.STATE_LOGGED_IN:
            return paid_rank
        if s.state != WaBotSession.STATE_LIAFI:
            return -1  # left for the normal flow
        return step_rank.get((s.session_context or {}).get("liafi_step", "menu"), 0)

    ranks = [rank(s) for s in sessions]
    started = sum(1 for r in ranks if r >= 0)
    funnel = []
    for i, (label, _) in enumerate(FUNNEL + [("Paid", ())]):
        reached = sum(1 for r in ranks if r >= i)
        funnel.append({"label": label, "reached": reached,
                       "pct": round(reached * 100 / started) if started else 0})

    now = datetime.datetime.now()
    stuck = []
    for s in sorted((s for s, r in zip(sessions, ranks) if 0 <= r < paid_rank),
                    key=lambda s: s.last_message_at or now, reverse=True)[:stuck_limit]:
        data, ctx = s.registration_data or {}, s.session_context or {}
        idle = now - s.last_message_at if s.last_message_at else None
        reminder = ctx.get("liafi_reminder") or {}
        stuck.append({
            "phone": s.phone_number,
            "name": data.get("fullname") or "",
            "email": data.get("email") or "",
            "step": STEP_LABELS.get(ctx.get("liafi_step", "menu"), "Welcome menu"),
            "plan": data.get("plan_name") or "",
            "last_at": s.last_message_at,
            "idle_hours": round(idle.total_seconds() / 3600, 1) if idle else None,
            "reminded": reminder.get("at", ""),
            "language": (data.get("liafi") or {}).get("language", "en"),
        })

    plans = list(
        AgentSubscription.objects.filter(agent_id__in=list(liafi_agent_ids()), payment_status="completed")
        .values("selected_plan").annotate(count=Count("id"), revenue=Sum("registration_amount")).order_by("-count")
    )
    return {"funnel": funnel, "stuck": stuck, "plans": plans,
            "revenue": sum(float(p["revenue"] or 0) for p in plans),
            "reminders": reminder_settings()}
