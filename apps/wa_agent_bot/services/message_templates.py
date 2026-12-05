"""
Admin-editable WhatsApp texts: notification templates and keyword auto-replies.

Both live in SiteSetting (one JSON value each), so reading them per message is a cache hit.
"""

import logging
import re

logger = logging.getLogger(__name__)

TEMPLATES_SETTING = "wa_message_templates"
I18N_SETTING = "wa_message_templates_i18n"  # {key: {lang_code: text}}
LANGUAGE_SETTING = "wa_bot_message_language"
KEYWORDS_SETTING = "wa_keyword_replies"
MAX_TEMPLATE_LEN = 3000
MAX_KEYWORDS = 100

# key -> label, placeholders admins may use, default text (used when not overridden or when an edit is broken)
TEMPLATES = {
    "lead_alert": {
        "label": "New lead alert (to agent)",
        "placeholders": [
            "agent_name",
            "customer_name",
            "customer_mobile",
            "customer_email",
            "interested_in",
            "pincode",
            "requirement",
            "dashboard_url",
        ],
        "default": (
            "🔔 *New Lead on PadosiAgent!*\n\n"
            "👤 *Name:* {customer_name}\n"
            "📱 *Mobile:* {customer_mobile}\n"
            "📧 *Email:* {customer_email}\n"
            "🛡️ *Interested in:* {interested_in}\n"
            "📍 *Pincode:* {pincode}\n"
            "📝 *Requirement:* {requirement}\n\n"
            "👉 View all leads: {dashboard_url}\n"
            "_Please contact the customer soon._"
        ),
    },
    "card_view_alert": {
        "label": "Card shown in a pincode search (to agent, max once a day)",
        "placeholders": ["agent_name", "pincode", "dashboard_url"],
        "default": (
            "👀 *Hi {agent_name}!*\n\n"
            "A client searched for agents in pincode *{pincode}* and your card was shown to them on PadosiAgent.\n\n"
            "👉 See your views and leads: {dashboard_url}"
        ),
    },
    "profile_view_alert": {
        "label": "Profile viewed by a client (to agent, max once a day)",
        "placeholders": ["agent_name", "dashboard_url"],
        "default": (
            "👀 *Hi {agent_name}!*\n\n"
            "A client just viewed your profile on PadosiAgent.\n\n"
            "👉 See your views and leads: {dashboard_url}"
        ),
    },
    "approval": {
        "label": "Account approved (to agent)",
        "placeholders": ["agent_name", "profile_url", "card_url", "dashboard_url"],
        "default": (
            "🎉 *Congratulations, {agent_name}!* 🌟\n\n"
            "Great news! Your PadosiAgent account has been *APPROVED* by our admin team! 🚀\n"
            "Your public profile and digital visiting card are now *LIVE* and visible to clients.\n\n"
            "🌐 *Public Profile Link:*\n{profile_url}\n\n"
            "📇 *Digital Visiting Card:*\n{card_url}\n\n"
            "📊 *Agent Dashboard:*\n{dashboard_url}\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "👉 *Next Steps:*\n"
            "1. Share your Digital Visiting Card with clients on WhatsApp & Social Media\n"
            "2. Log in to your dashboard to view customer leads and reviews\n\n"
            "💬 *WhatsApp Agent Assistant is Ready!*\n"
            "Type *card* to view your visiting card link, or *help* for all commands."
        ),
    },
    "rejection": {
        "label": "Account not approved (to agent)",
        "placeholders": ["agent_name", "reason"],
        "default": (
            "Dear {agent_name},\n\n"
            "Your application on PadosiAgent has been reviewed by the admin team.\n"
            "*Reason:* {reason}\n\n"
            "Status: *Not Approved / Action Required*\n\n"
            "Please reach out to our support team at support@padosiagent.com if you believe this is "
            "an error or need assistance updating your documents."
        ),
    },
    "welcome": {
        "label": "Payment received + login details (to agent)",
        "placeholders": ["agent_name", "login_url", "email", "password", "plan"],
        "default": (
            "🎉 *Payment Received, {agent_name}!* 🚀\n"
            "Your payment was successfully verified and your registration is submitted for *Admin Approval*.\n\n"
            "⏳ *Account Status:* Pending Admin Approval\n"
            "Our admin team will review your application shortly. Once approved, your public profile and "
            "digital visiting card will go *LIVE*!\n\n"
            "🔑 *Your Portal Login Credentials:*\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "🌐 *Login URL:* {login_url}\n"
            "📧 *Email / User ID:* {email}\n"
            "🔒 *Password:* `{password}` _(Your registered mobile number)_\n"
            "📦 *Selected Plan:* {plan}\n\n"
            "━━━━━━━━━━━━━━━━━━━━━\n"
            "👉 *What you can do now:*\n"
            "1. Login to your dashboard using your mobile number as password\n"
            "2. Review your personal profile and business details\n"
            "3. You will receive an instant WhatsApp alert here as soon as the admin approves your account!\n\n"
            "💬 *WhatsApp Agent Assistant is Ready!*\n"
            "Type *status* anytime to check your approval status, or *help* to see all commands."
        ),
    },
}


# ── LIAFI event flow (services/liafi_flow.py) ─────────────────────────────
# Editable here like the messages above. The English default comes from liafi_i18n.json, which also
# holds the built-in copy for the agent's language; an admin translation for that language wins.
LIAFI_WELCOME = (
    "Hello! 👋\n\n"
    "PadosiAgent warmly welcomes you to Vijayawada for the *LIAFI General Council Meeting*.\n\n"
    "🤝 LIAFI is fighting for your Rights.\n"
    "🚀 PadosiAgent empowers you with Digital Powers.\n\n"
    "In just 6 months, we have become the Digital Partner of *1,200+ Expert Insurance Agents*, "
    "helping them build relationships with *1,500+ new nearby customers*.\n\n"
    "Today, customers searching online for insurance services need experienced insurance professionals like YOU!\n"
    "It's time to become visible where your customers are searching.\n\n"
    "Let's get you started.\n\n"
    "1️⃣ 🚀 Register Now\n"
    "2️⃣ 🌐 Change Language\n"
    "3️⃣ 🏆 Mission MDRT 2027\n\n"
    "👉 Reply 1, 2 or 3"
)

_LIAFI_MESSAGES = (
    ("welcome", "01 Welcome (first message; keep the 1 / 2 / 3 menu)", []),
    ("regIntro", "03 Registration intro", []),
    ("askName", "Ask full name", []),
    ("askEmail", "Ask email", []),
    ("emailRetry", "Email looks invalid", []),
    ("emailTaken", "Email already registered", []),
    ("askBranch", "Ask LIC branch code", []),
    ("profile", "04 Profile reserved", ["name", "link"]),
    ("activate", "Payment link", ["url"]),
    ("app", "App download link", ["url"]),
    ("contacts", "07 Save our contacts", ["sales", "support"]),
    ("activatedIntro", "05 Activated (after payment): opening", ["name", "plan"]),
    ("activatedApp", "05 Activated: app step", ["n", "url"]),
    ("activatedShare", "05 Activated: share-profile step", ["n", "link"]),
    ("activatedOutro", "05 Activated: closing", []),
    ("reminderIntro", "Reminder to people who stopped part-way (first line)", []),
    (
        "branchInfo",
        "LIC branch details in the profile-reserved message (code found in the LIC branch list)",
        ["code", "name", "division", "zone", "incharge", "phone"],
    ),
    ("mdrt", "Mission MDRT 2027 (welcome button 3): text and link", ["link"]),
)


def _register_liafi_messages():
    import json
    import os

    with open(
        os.path.join(os.path.dirname(__file__), "liafi_i18n.json"), encoding="utf-8"
    ) as f:
        english = json.load(f)["en"]
    for key, label, placeholders in _LIAFI_MESSAGES:
        TEMPLATES["liafi_" + key] = {
            "label": "LIAFI · " + label,
            "placeholders": placeholders,
            "default": LIAFI_WELCOME if key == "welcome" else english[key],
        }


_register_liafi_messages()

# Mission MDRT 2027: the bot's two replies when a visitor's "Claim all Freebies" request arrives
# (services/mdrt2027.claim_from_whatsapp), sent in the language the visitor chose on the page.
TEMPLATES["mdrt_reply1"] = {
    "label": "MDRT 2027 · Auto-reply 1: congratulations",
    "placeholders": ["name"],
    "default": (
        "Dear {name}, Congratulations!!! 🎉\n\nYou had take the 1st step of *MissionMDRT2027*.\n\n"
        "Global MDRT is Celebrating its *100th Anniversary* in 2027. Be part of the International Conference."
    ),
}
TEMPLATES["mdrt_reply2"] = {
    "label": "MDRT 2027 · Auto-reply 2: stall picture caption",
    "placeholders": [],
    "default": "📍 Visit & Collect your Freebies from *PadosiAgent Stall*",
}

# Anything inside braces, so {name.attr} / {name:fmt} are rejected rather than formatted.
_PLACEHOLDER_RE = re.compile(r"{([^{}]*)}")


def _setting(key, default):
    from apps.home.models.site_setting import SiteSetting

    try:
        val = SiteSetting.get_value(key, default)
    except Exception as e:  # settings unreadable: still send, with the built-in texts
        logger.error(f"[WA-Templates] Could not read {key}: {e}")
        return default
    return val if isinstance(val, type(default)) else default


def get_overrides():
    return _setting(TEMPLATES_SETTING, {})


def get_translations():
    return _setting(I18N_SETTING, {})


def get_language():
    from apps.home.services.message_languages import normalize_lang

    return normalize_lang(_setting(LANGUAGE_SETTING, "en"))


def template_errors(key, text):
    """Return a list of problems with an admin-edited template ([] when it is safe to save)."""
    errors = []
    if len(text) > MAX_TEMPLATE_LEN:
        errors.append(f"Message is longer than {MAX_TEMPLATE_LEN} characters.")
    unknown = sorted(
        {p for p in _PLACEHOLDER_RE.findall(text)} - set(TEMPLATES[key]["placeholders"])
    )
    if unknown:
        errors.append(
            "Unknown placeholder(s): " + ", ".join("{" + p + "}" for p in unknown)
        )
    try:
        text.format_map({p: "" for p in TEMPLATES[key]["placeholders"]})
    except (ValueError, IndexError, KeyError, AttributeError) as e:
        errors.append(
            f"Invalid braces: {e}. Use only {{placeholder}} names listed below."
        )
    return errors


def _fill(text, values):
    unknown = set(_PLACEHOLDER_RE.findall(text)) - set(values)
    if unknown:
        raise KeyError(", ".join(sorted(unknown)))
    # A line whose placeholder has no value (e.g. no email given) is left out instead of showing a blank.
    empty = {k for k, v in values.items() if not v}
    kept = [
        line
        for line in text.splitlines()
        if not (set(_PLACEHOLDER_RE.findall(line)) & empty)
    ]
    return "\n".join(kept).format_map(values)


def render(key, _lang=None, **context):
    """Fill a template with context. Falls back to the default text if an admin edit is broken.

    Uses the admin's "Bot message language" when a saved translation exists, else the base text.
    """
    from apps.home.services.message_languages import pick

    spec = TEMPLATES[key]
    values = {
        p: ("" if context.get(p) is None else str(context.get(p)).strip())
        for p in spec["placeholders"]
    }
    text = get_overrides().get(key) or spec["default"]
    lang = (
        _lang or get_language()
    )  # _lang: a per-recipient language (e.g. the MDRT visitor's)
    if lang != "en":
        translated = pick(text, (get_translations().get(key) or {}), lang)
        if translated != text and not template_errors(key, translated):
            try:
                return _fill(translated, values)
            except (ValueError, IndexError, KeyError, AttributeError) as e:
                logger.error(
                    f"[WA-Templates] Broken {lang} translation of '{key}', using base: {e}"
                )
    try:
        return _fill(text, values)
    except (ValueError, IndexError, KeyError, AttributeError) as e:
        logger.error(f"[WA-Templates] Broken template '{key}', using default: {e}")
        return _fill(spec["default"], values)


def get_keyword_replies():
    return _setting(KEYWORDS_SETTING, [])


def match_keyword_reply(text):
    """Admin auto-reply for an incoming message, or None. 'exact' compares the whole message, 'contains' any part."""
    msg = (text or "").strip().lower()
    if not msg:
        return None
    for rule in get_keyword_replies():
        if not rule.get("active", True):
            continue
        keyword = (rule.get("keyword") or "").strip().lower()
        if keyword and (
            msg == keyword if rule.get("match") != "contains" else keyword in msg
        ):
            return rule.get("reply") or None
    return None
