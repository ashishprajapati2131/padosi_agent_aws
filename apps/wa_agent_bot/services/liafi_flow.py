"""
WhatsApp flow for the LIAFI General Council Meeting (Vijayawada).

An agent types LIAFI (or anything, while event mode is ON in Admin → WhatsApp & OpenWA Hub):
welcome offer → optional language → name, email, LIAFI branch code → the agent and a Razorpay
link are created (same path as the bot's plan step) → profile-reserved menu
(activate / app / contacts / change plan). After payment, payment_service sends the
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
from .message_sender import with_choices, with_form, with_intro
from . import flow_switches

logger = logging.getLogger(__name__)

TRIGGER_KEYWORD = "liafi"
SETTING_START_KEYWORDS = "liafi_start_keywords"  # Hub → LIAFI panel; empty = TRIGGER_KEYWORD

# SiteSetting keys, edited in the Hub's LIAFI panel.
SETTING_SALES = "liafi_sales_number"
SETTING_SUPPORT = "liafi_support_number"
SETTING_APP_LINK = "liafi_app_link"
SETTING_REMINDER_ON = "liafi_reminder_enabled"
SETTING_REMINDER_HOURS = "liafi_reminder_hours"
SETTING_WELCOME_IMAGE = "liafi_welcome_image"  # picture on the first message (Hub upload)
SETTING_CONTACT_IMAGE = "liafi_contact_image"  # optional picture sent before the contact cards
# Meta Flow id of the name / email / branch code form (Hub -> LIAFI panel). Empty = typed questions.
SETTING_FORM_FLOW_ID = "liafi_form_flow_id"
# Field names in that form; the answers arrive as "full_name: ..." lines (OpenWA's form reply text).
FORM_FIELDS = (("full_name", "name"), ("email", "email"), ("branch_code", "branch"))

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
        "sales_number": _setting(SETTING_SALES),
        "support_number": _setting(SETTING_SUPPORT),
        "app_link_override": _setting(SETTING_APP_LINK),
        "app_link": app_link(),
        "sales_effective": sales,
        "support_effective": support,
        "form_flow_id": _setting(SETTING_FORM_FLOW_ID),
        "start_keywords": ", ".join(start_keywords()),
        "contact_image": _setting(SETTING_CONTACT_IMAGE),
        "welcome_image": _setting(SETTING_WELCOME_IMAGE),
    }


FORM_DEFINITION = {
    "screens": [{
        "id": "register",
        "title": "Register",
        "components": [
            {"id": "intro", "type": "text", "text": "Your PadosiAgent profile details"},
            {"id": "f1", "type": "short_text", "name": "full_name", "label": "Full name", "required": True},
            {"id": "f2", "type": "short_text", "name": "email", "label": "Email", "required": True,
             "inputType": "email"},
            {"id": "f3", "type": "short_text", "name": "branch_code", "label": "LIC branch code", "required": True},
        ],
    }],
}

FORM_NAME = "PadosiAgent LIAFI registration (LIC branch)"  # new name: Meta keeps a published form as it is


def create_registration_form():
    """Create and publish the name / email / branch code form on the bot's official WhatsApp number
    (OpenWA -> Meta) and save its Flow id. Returns (ok, message)."""
    import requests
    from apps.home.models.site_setting import SiteSetting
    from .openwa_admin_service import _get_headers, get_openwa_config

    cfg = get_openwa_config()
    if not cfg["base_url"] or not cfg["session_id"]:
        return False, "Set the OpenWA server URL and session first."
    base = cfg["base_url"] if cfg["base_url"].endswith("/api") else cfg["base_url"] + "/api"
    try:
        # Reuse the form if it is already on OpenWA: Meta refuses a second flow with the same name.
        res = requests.get(f"{base}/whatsapp-forms", headers=_get_headers(), timeout=20)
        forms = res.json() if res.status_code == 200 else []
        same = [f for f in forms if isinstance(f, dict) and f.get("name") == FORM_NAME]
        # The copy that already has a Meta flow first: only that one can be published under this name.
        existing = max(same, key=lambda f: (f.get("status") == "published", bool(f.get("metaFlowId"))), default=None)
        if existing and existing.get("status") == "published" and existing.get("metaFlowId"):
            SiteSetting.set_value(SETTING_FORM_FLOW_ID, str(existing["metaFlowId"]), group="whatsapp")
            return True, f"Form already published (Flow ID {existing['metaFlowId']}). Saved."
        if existing:
            form_id = existing["id"]
            requests.put(f"{base}/whatsapp-forms/{form_id}", headers=_get_headers(), timeout=20,
                         json={"definition": FORM_DEFINITION})
        else:
            res = requests.post(f"{base}/whatsapp-forms", headers=_get_headers(), timeout=20, json={
                "name": FORM_NAME, "category": "SIGN_UP", "definition": FORM_DEFINITION})
            if res.status_code not in (200, 201):
                return False, f"OpenWA could not create the form (HTTP {res.status_code}): {res.text[:200]}"
            form_id = res.json()["id"]
        res = requests.post(f"{base}/whatsapp-forms/{form_id}/publish", headers=_get_headers(), timeout=60,
                            json={"sessionId": cfg["session_id"]})
        body = res.json() if res.text else {}
    except (requests.RequestException, ValueError, KeyError) as e:
        return False, f"Could not reach OpenWA: {e}"
    if res.status_code not in (200, 201):
        return False, f"Publishing failed (HTTP {res.status_code}): {str(body.get('message', res.text))[:200]}"
    if not body.get("published"):
        return False, "Meta rejected the form: " + "; ".join(body.get("errors") or ["unknown error"])
    SiteSetting.set_value(SETTING_FORM_FLOW_ID, str(body["metaFlowId"]), group="whatsapp")
    return True, f"Form published (Flow ID {body['metaFlowId']}). New registrations get it now."


# ── Text helpers ────────────────────────────────────────────────────────


def _lang(session):
    lang = (session.registration_data or {}).get("liafi", {}).get("language", "en")
    return lang if lang in TEXT else "en"


def _mdrt(session, lang):
    """Mission MDRT 2027 text, its page link tagged with this chat so the page can prefill and track it."""
    from .mdrt2027 import PAGE_PATH, tag_link
    from .site_url import bot_site_url

    # Admin copies saved before {link} existed still hold the literal URL; tag_link covers both.
    return tag_link(_fill(_t(lang, "mdrt"), link=bot_site_url() + PAGE_PATH), session)


def _t(lang, key):
    """Admin edit (Hub → Messages & Keywords) for this language first, else the built-in text."""
    from . import message_templates as mt

    name = "liafi_" + key
    if name in mt.TEMPLATES:
        edited = mt.get_overrides().get(name) if lang == "en" else (mt.get_translations().get(name) or {}).get(lang)
        if isinstance(edited, str) and edited.strip() and not mt.template_errors(name, edited):
            return edited
    built_in = TEXT.get(lang, TEXT["en"]).get(key) or TEXT["en"].get(key)
    return built_in if built_in is not None else mt.TEMPLATES[name]["default"]


def _fill(text, **values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", str(value))
    return text


def _send_contact_cards(session):
    """Contact Us: the Hub's contact picture, if one is set, then Sales and Support as contact cards
    that save in one tap. The reply text after them still lists the numbers, so nothing is lost if a
    card fails."""
    from .message_sender import send_contact_message, send_image_message
    from ..simulator_views import SIMULATOR_PHONE

    if session.phone_number == SIMULATOR_PHONE:  # the admin Web Simulator: no real WhatsApp sends
        return
    sales, support = contact_numbers()
    image = _setting(SETTING_CONTACT_IMAGE)
    if image:
        send_image_message(session.phone_number, image, "", session=session)
    for name, number in (("PadosiAgent Sales", sales), ("PadosiAgent Support", support)):
        if number:
            send_contact_message(session.phone_number, name, number, session=session)


def _contacts(lang):
    sales, support = contact_numbers()
    return _fill(_t(lang, "contacts"), sales=sales or "—", support=support or "—")


def _profile_menu(lang, intro=""):
    labels = _t(lang, "profileButtons") + [_t(lang, "contactLabel"), _t(lang, "changePlanLabel")]
    menu = "\n".join(f"{i}️⃣ {label}" for i, label in enumerate(labels, 1))
    text = (intro + "\n\n" if intro else "") + menu + "\n\n👉 1 / 2 / 3 / 4"
    return with_choices(text, [(f"profile:{i}", label) for i, label in enumerate(labels, 1)], "Options")


WELCOME_CHOICES = [("menu:1", "🚀 Register Now"), ("menu:2", "🌐 Change Language"),
                   ("menu:4", "🏆 Mission MDRT 2027")]
# Contact Us: in reminders and the profile menu (menu:3 also answers taps on older welcome messages).
CONTACT_CHOICE = ("menu:3", "📞 Contact Us")
# Welcome button ids → what they mean. Typed numbers follow the plain-text welcome: 1, 2, 3 = MDRT.
MENU_WORDS = {"1": "register", "2": "language", "3": "contact", "4": "mdrt"}


def _welcome(lang, text=None, image=None):
    return with_choices(text or _t(lang, "welcome"), WELCOME_CHOICES, image=image)


def _language_menu():
    return with_choices(LANGUAGE_MENU, [(f"lang:{i}", label) for i, (_, label) in enumerate(LANGUAGES, 1)], "Language")


def _ask_details(lang):
    """Registration starts: the form (name, email, branch code) when one is set, else the typed questions."""
    text = _t(lang, "regIntro") + "\n\n" + _t(lang, "askName")
    return with_form(text, _setting(SETTING_FORM_FLOW_ID), _t(lang, "regIntro"), "📝 Fill details", "liafi")


def _form_answers(text):
    """{"name": ..., "email": ..., "branch": ...} from a submitted form, else None."""
    pairs = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
    pairs = {k.strip(): v.strip() for k, v in pairs.items()}
    if all(field in pairs for field, _ in FORM_FIELDS):
        return {step: pairs[field] for field, step in FORM_FIELDS}
    return None


def _apply_form(session, answers):
    """Each answer goes through its own step, so the checks are the typed flow's; the first failing one
    stays as the open question in chat."""
    reply = None
    for _, step in FORM_FIELDS:
        if (session.session_context or {}).get("liafi_step") != step:
            continue  # answered already, by typing
        reply = handle(session, answers[step], answers[step].lower())
        if (session.session_context or {}).get("liafi_step") == step:
            return reply
    return reply


# Digital Growth Plans offered to LIAFI agents: every live plan except Limited Edition,
# with Professional (₹14,999) pre-selected for the first payment link.
LIAFI_HIDDEN_GROWTH_PLANS = frozenset({"gp_limited"})
LIAFI_DEFAULT_GROWTH_PLAN = "gp_professional"


def _plans_by_price():
    """Plans the LIAFI flow offers.

    Growth plans live: cheapest first, without Limited Edition. Classic plans:
    highest first, as before.
    """
    from apps.agents.services.growth_plans import is_growth_slug

    from .payment_service import get_available_plans

    plans = list(get_available_plans().values())
    if any(is_growth_slug(p["key"]) for p in plans):
        plans = [p for p in plans if p["key"] not in LIAFI_HIDDEN_GROWTH_PLANS]
        return sorted(plans, key=lambda p: p["total"])
    return sorted(plans, key=lambda p: p["total"], reverse=True)


def _default_plan(plans):
    """Plan of the first payment link: Professional growth plan when offered, else the first."""
    for plan in plans:
        if plan["key"] == LIAFI_DEFAULT_GROWTH_PLAN:
            return plan
    return plans[0] if plans else None


def _plan_menu(lang, session=None):
    from apps.agents.services.growth_plans import inr

    plans = _plans_by_price()
    current = ((session.registration_data or {}).get("plan_name") if session else "") or ""
    lines = [
        f"{i}️⃣ *{p['name']}* — ₹{inr(p['total'])}" + (" ✅" if current and p["name"] == current else "")
        for i, p in enumerate(plans, 1)
    ]
    choices = [(f"plan:{i}", p["name"], f"₹{inr(p['total'])}") for i, p in enumerate(plans, 1)]
    return with_choices(_t(lang, "choosePlan") + "\n\n" + "\n".join(lines), choices, "Plans")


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


def start_keywords():
    """The words that start the LIAFI flow (Hub → LIAFI panel), lower case; LIAFI by default."""
    words = [re.sub(r"\s+", " ", w).strip().lower() for w in _setting(SETTING_START_KEYWORDS).split(",")]
    return [w for w in words if w] or [TRIGGER_KEYWORD]


def wants_liafi(text_lower):
    if not flow_switches.is_on(flow_switches.LIAFI):
        return False
    # Whole word, so "LIAFI.", "LIAFI!" and "hi liafi" count but "liafix" doesn't.
    return any(re.search(r"\b" + re.escape(word) + r"\b", text_lower) for word in start_keywords())


def is_liafi_command(text_lower):
    """The message is just a start keyword ("LIAFI", "liafi!"). Used mid-conversation, where an answer
    may contain the word, e.g. a branch code "LIAFI-VJA-02" or an email "name.liafi@gmail.com"."""
    if not flow_switches.is_on(flow_switches.LIAFI):
        return False
    message = re.sub(r"\s+", " ", re.sub(r"^\W+|\W+$", "", text_lower or ""))
    return message in start_keywords()


def start(session):
    session.state = WaBotSession.STATE_LIAFI
    session.registration_data = {"liafi": {"language": "en"}}
    session.session_context = {**(session.session_context or {}), "liafi_step": "menu"}
    session.save()
    return _welcome("en", image=_setting(SETTING_WELCOME_IMAGE) or None)


def _set_step(session, step):
    session.session_context = {**(session.session_context or {}), "liafi_step": step}
    session.save()


BUTTON_ID = re.compile(r"(menu|lang|profile|plan):(\d+)")
STEP_OF_MENU = {"menu": "menu", "lang": "lang", "profile": "profile", "plan": "plan"}


def _current(session, lang):
    """The open question or menu of this chat's step, in `lang`."""
    step = (session.session_context or {}).get("liafi_step", "menu")
    data = session.registration_data or {}
    if step == "lang":
        return _language_menu()
    if step in ("name", "email", "branch"):
        return _t(lang, {"name": "askName", "email": "askEmail", "branch": "askBranch"}[step])
    if step == "profile":
        return _profile_menu(lang, _activate_text(lang, data))
    if step == "plan":
        return _plan_menu(lang)
    return _welcome(lang)


def _old_button(session, menu, number, step, lang):
    """A button tapped on an earlier message than the current step's: do what that button says
    without losing the agent's place."""
    if menu == "menu" and number == "4":  # Mission MDRT 2027: its text and link, wherever the agent is
        return _mdrt(session, lang)
    if menu == "menu" and step == "lang":  # welcome buttons while the language list is open
        _set_step(session, "menu")
        return handle(session, MENU_WORDS.get(number, number), MENU_WORDS.get(number, number))
    if menu == "menu" and number == "2":  # change language, then come back here
        _set_step(session, "lang")
        session.session_context = {**session.session_context, "liafi_return": step}
        session.save()
        return _language_menu()
    if menu == "menu" and number == "3":
        _send_contact_cards(session)
        if step == "profile":
            return _profile_menu(lang, _contacts(lang))
        return with_intro(_contacts(lang), _current(session, lang))
    if menu == "lang":
        codes = [code for code, _ in LANGUAGES]
        if 1 <= int(number) <= len(codes):
            data = session.registration_data or {}
            data.setdefault("liafi", {})["language"] = codes[int(number) - 1]
            session.registration_data = data
            session.save()
            lang = codes[int(number) - 1]
        return _current(session, lang)
    if menu == "profile" and step == "plan":
        _set_step(session, "profile")
        return _handle_profile_menu(session, number, lang)
    if menu == "plan" and step == "profile":
        _set_step(session, "plan")
        return handle(session, number, number)
    return _current(session, lang)  # e.g. Register again while already registering


def handle(session, text, text_lower):
    step = (session.session_context or {}).get("liafi_step", "menu")
    lang = _lang(session)
    data = session.registration_data or {}

    answers = _form_answers(text) if step in ("name", "email", "branch") else None
    if answers:
        return _apply_form(session, answers)

    tapped = BUTTON_ID.fullmatch(text_lower)
    if tapped:
        menu, number = tapped.groups()
        if STEP_OF_MENU[menu] != step:
            return _old_button(session, menu, number, step, lang)
        # A button of the current menu works like typing it (welcome buttons by meaning: ids and typed
        # numbers differ there since Contact Us left the welcome).
        text = text_lower = MENU_WORDS.get(number, number) if menu == "menu" else number

    if step == "menu":
        if text_lower in ("1", "register", "register now"):
            _set_step(session, "name")
            return _ask_details(lang)
        if text_lower in ("2", "language", "change language"):
            _set_step(session, "lang")
            return _language_menu()
        if text_lower in ("3", "mdrt", "mission mdrt 2027"):
            return _mdrt(session, lang)
        if text_lower in ("contact", "contact us"):
            _send_contact_cards(session)
            return _welcome(lang, _contacts(lang) + "\n\n👉 1 / 2 / 3")
        return _welcome(lang)

    if step == "lang":
        codes = [code for code, _ in LANGUAGES]
        labels = {label.lower(): code for code, label in LANGUAGES}
        choice = (
            codes[int(text) - 1]
            if text.isdigit() and 1 <= int(text) <= len(codes)
            else labels.get(text_lower)
        )
        if not choice:
            return _language_menu()
        data.setdefault("liafi", {})["language"] = choice
        session.registration_data = data
        context = dict(session.session_context or {})
        back = context.pop("liafi_return", None)  # language changed mid-way: back to that step
        context["liafi_step"] = back or "name"
        session.session_context = context
        session.save()
        return _current(session, choice) if back else _ask_details(choice)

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
        from . import lic_branches

        branch = lic_branches.find(code)
        liafi = data.setdefault("liafi", {})
        liafi["branch_code"] = branch.code if branch else code
        if branch:  # unknown codes are accepted: the profile message just shows no branch details
            liafi["lic_branch"] = lic_branches.details(branch)
        else:
            liafi.pop("lic_branch", None)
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
            return _plan_menu(lang, session)
        return _make_payment_link(session, lang, plans[int(text) - 1]["key"])

    _set_step(session, "menu")
    return _welcome(lang)


def safe_handle(session, text, text_lower):
    """handle(), but a failure mid-registration asks for the same answer again (with the support
    numbers) instead of the generic "something went wrong, type restart"; the Hub still shows it."""
    from django.db import transaction

    from . import webhook_trace

    try:
        with transaction.atomic():  # a failed step leaves nothing half-saved
            return handle(session, text, text_lower)
    except Exception as e:
        step = (session.session_context or {}).get("liafi_step", "menu")
        logger.exception(f"[WA-Bot] LIAFI step {step} failed")
        webhook_trace.record(webhook_trace.FAILED, f"Error in the LIAFI flow (step: {step}): "
                             f"{type(e).__name__}: {str(e)[:150]}", session.phone_number, text)
        lang = _lang(session)
        return "\U0001f614 Sorry, that did not go through. Please send your answer again.\n\n" + _contacts(lang)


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


def branch_info(lang, branch):
    """The LIC branch block of the profile-reserved message; lines without a value are left out."""
    text = _fill(_t(lang, "branchInfo"), **{k: branch.get(k, "") for k in ("code", "name", "division", "zone",
                                                                            "incharge", "phone")})
    return "\n".join(line for line in text.splitlines() if not line.rstrip().endswith(":"))


def _reserve_profile(session, lang):
    """Create the agent + Razorpay link (pending payment) and send the profile-reserved message."""
    from .payment_service import create_plan_payment_link

    default = _default_plan(_plans_by_price())
    if default is None:
        return _contacts(lang)
    info = create_plan_payment_link(session, default["key"])
    if info.get("error") == "plan_unavailable":  # switched off between menu and link
        _set_step(session, "plan")
        return _plan_menu(lang)
    if not info.get("success"):
        # Only failure mode is an email owned by another account: ask for a different one.
        _set_step(session, "email")
        return _t(lang, "emailTaken")

    agent = info["agent"]
    draft = (
        agent.registration_draft if isinstance(agent.registration_draft, dict) else {}
    )
    liafi = session.registration_data["liafi"]
    draft["liafi"] = {
        "branch_code": liafi.get("branch_code", ""),
        "language": lang,
        **({"lic_branch": liafi["lic_branch"]} if liafi.get("lic_branch") else {}),
    }
    agent.registration_draft = draft
    agent.save(update_fields=["registration_draft"])

    _set_step(session, "profile")
    intro = _fill(_t(lang, "profile"), name=agent.fullname, link=_profile_url(agent))
    if liafi.get("lic_branch"):
        intro += "\n\n" + branch_info(lang, liafi["lic_branch"])
    # The payment link rides along, saving the agent a tap and the bot a message.
    return _profile_menu(lang, intro + "\n\n" + _activate_text(lang, session.registration_data or {}))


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
        _send_contact_cards(session)
        return _profile_menu(lang, _contacts(lang))
    if text_lower in ("4", "plan", "change plan", "change"):
        _set_step(session, "plan")
        return _plan_menu(lang, session)
    return _profile_menu(lang)


def _make_payment_link(session, lang, plan_key):
    """A fresh Razorpay link for the chosen plan; create_plan_payment_link retires the old one."""
    from .payment_service import create_plan_payment_link

    info = create_plan_payment_link(session, plan_key)
    if info.get("error") == "plan_unavailable":  # switched off between menu and link
        _set_step(session, "plan")
        return _plan_menu(lang)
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
    n = 0
    link = app_link()
    if link:
        n = 1
        parts.append(_fill(_t(lang, "activatedApp"), n=n, url=link))
    parts.append(_fill(_t(lang, "activatedShare"), n=n + 1, link=_profile_url(agent)))
    parts.append(_t(lang, "activatedOutro"))
    return "\n\n".join(parts)


def stats():
    """Counts for the Hub panel: registrations and paid."""
    from apps.agents.models import Agent

    registered = Agent.objects.filter(pk__in=list(liafi_agent_ids()))
    total = registered.count()
    paid = registered.exclude(status__in=("incomplete", "pending_payment")).count()
    return {
        "registered": total,
        "paid": paid,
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
    prompts = {  # with a Contact Us button where the step has room for it; built lazily, only one is sent
        "menu": lambda: with_choices(_t(lang, "reminderMenu"), [WELCOME_CHOICES[0], CONTACT_CHOICE]),
        "lang": _language_menu,
        "name": lambda: with_choices(_t(lang, "askName"), [CONTACT_CHOICE]),
        "email": lambda: with_choices(_t(lang, "askEmail"), [CONTACT_CHOICE]),
        "branch": lambda: with_choices(_t(lang, "askBranch"), [CONTACT_CHOICE]),
        "profile": lambda: _profile_menu(lang, _activate_text(lang, data)),
        "plan": lambda: _plan_menu(lang),
    }
    return with_intro(_t(lang, "reminderIntro"), prompts.get(step, prompts["menu"])())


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


# ── Cost & revenue (Hub → LIAFI cost card) ────────────────────────────
# Meta's rates change a few times a year, so they are settings; defaults = India rate card, Nov 2026.
COST_SETTINGS = (
    ("liafi_cost_service_rate", "Service message (bot reply in the 24-hour window), Rs", 0.115),
    ("liafi_cost_free_service", "Free service messages per number per month", 1000),
    ("liafi_cost_utility_rate", "Utility template (message after the 24-hour window), Rs", 0.115),
    ("liafi_cost_marketing_rate", "Marketing template (offers, broadcasts), Rs", 0.8631),
    ("liafi_cost_gst_pct", "GST %", 18),
    ("liafi_cost_gateway_pct", "Razorpay fee % (GST is added on the fee)", 2),
)

# Bot messages in one complete registration: (step, messages with the form, messages typed one by one).
RUN_STEPS = (
    ("Agent sends LIAFI: welcome with 3 buttons", 1, 1),
    ("Taps Register: the form (typed: asks the name)", 1, 1),
    ("Sends details: profile reserved + payment link + menu (typed: email and branch code questions first)", 1, 3),
    ("Pays: 'profile activated' message", 1, 1),
)


def cost_rates():
    from apps.home.models.site_setting import SiteSetting

    rates = {}
    for key, _, default in COST_SETTINGS:
        try:
            value = float(SiteSetting.get_value(key, default))
        except (TypeError, ValueError):
            value = float(default)
        rates[key.removeprefix("liafi_cost_")] = max(value, 0.0)
    return rates


def message_prices():
    """One message's price incl. GST, per Meta category, plus the flow totals (Hub flow page)."""
    rates = cost_rates()
    gst = 1 + rates["gst_pct"] / 100
    service = rates["service_rate"] * gst
    msgs_form = sum(step[1] for step in RUN_STEPS)
    msgs_typed = sum(step[2] for step in RUN_STEPS)
    return {
        "service": service,
        "utility": rates["utility_rate"] * gst,
        "marketing": rates["marketing_rate"] * gst,
        "free_service": int(rates["free_service"]),
        "gst_pct": rates["gst_pct"],
        "msgs_form": msgs_form,
        "msgs_typed": msgs_typed,
        "run_form": msgs_form * service,
        "run_typed": msgs_typed * service,
        "reminder_hours": reminder_settings()["hours"],
    }


def _money(plan_total, rates, wa_messages):
    """What one paid registration brings in after GST, the gateway fee and the WhatsApp messages."""
    gst = rates["gst_pct"] / 100
    base = plan_total / (1 + gst)  # plan prices include GST
    gateway = plan_total * rates["gateway_pct"] / 100 * (1 + gst)
    whatsapp = wa_messages * rates["service_rate"] * (1 + gst)
    return {"collected": plan_total, "gst": plan_total - base, "gateway": gateway, "whatsapp": whatsapp,
            "net": base - gateway - whatsapp}


def costing(liafi_analytics, now=None):
    """Per-user cost of the flow (theory) and what the event actually cost and earned (from the logs)."""
    import datetime

    from ..models import WaBotMessageLog

    rates = cost_rates()
    per_msg = rates["service_rate"] * (1 + rates["gst_pct"] / 100)
    plans = _plans_by_price()
    plan = _default_plan(plans) or {"name": "-", "total": 0}
    msgs_form = sum(step[1] for step in RUN_STEPS)
    msgs_typed = sum(step[2] for step in RUN_STEPS)
    one_run = {
        "steps": [{"label": label, "form": a, "typed": b} for label, a, b in RUN_STEPS],
        "msgs_form": msgs_form,
        "msgs_typed": msgs_typed,
        "per_msg": per_msg,
        "plan": plan,
        "form": _money(plan["total"], rates, msgs_form),
        "typed": _money(plan["total"], rates, msgs_typed),
        "plans": [{**p, "money": _money(p["total"], rates, msgs_form)} for p in plans],
    }

    ids = list(WaBotSession.objects.filter(registration_data__has_key="liafi").values_list("id", flat=True))
    logs = WaBotMessageLog.objects.filter(session_id__in=ids)
    sent = logs.filter(direction=WaBotMessageLog.DIRECTION_OUT, status=WaBotMessageLog.STATUS_SENT).count()
    failed = logs.filter(direction=WaBotMessageLog.DIRECTION_OUT, status=WaBotMessageLog.STATUS_FAILED).count()
    received = logs.filter(direction=WaBotMessageLog.DIRECTION_IN).count()
    reminders = logs.filter(category="liafi_reminder", status=WaBotMessageLog.STATUS_SENT).count()
    funnel = {row["label"]: row["reached"] for row in liafi_analytics["funnel"]}
    started, reserved, paid = funnel.get("Started", 0), funnel.get("Profile + payment link", 0), funnel.get("Paid", 0)

    now = now or datetime.datetime.now()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_sent = (WaBotMessageLog.objects.filter(direction=WaBotMessageLog.DIRECTION_OUT,
                                                 status=WaBotMessageLog.STATUS_SENT, created_at__gte=month_start)
                  .exclude(category="simulator").count())
    billable = max(0, month_sent - int(rates["free_service"]))

    revenue = float(liafi_analytics.get("revenue") or 0)
    gst = rates["gst_pct"] / 100
    whatsapp = sent * per_msg  # as if the free monthly allowance were already used up
    gateway = revenue * rates["gateway_pct"] / 100 * (1 + gst)
    actual = {
        "users": started, "reserved": reserved, "paid": paid,
        "conversion": round(paid * 100 / started, 1) if started else 0,
        "sent": sent, "failed": failed, "received": received, "reminders": reminders,
        "per_user": round(sent / started, 1) if started else 0,
        "whatsapp": whatsapp,
        "per_user_cost": whatsapp / started if started else 0,
        "per_paid_cost": whatsapp / paid if paid else 0,
        "revenue": revenue,
        "gst": revenue - revenue / (1 + gst),
        "gateway": gateway,
        "net": revenue / (1 + gst) - gateway - whatsapp,
        "month_sent": month_sent,
        "month_billable": billable,
        "month_bill": billable * per_msg,
    }
    settings = [{"key": key, "label": label, "value": rates[key.removeprefix("liafi_cost_")]}
                for key, label, _ in COST_SETTINGS]
    return {"rates": rates, "settings": settings, "one_run": one_run, "actual": actual}
