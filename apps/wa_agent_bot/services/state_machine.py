"""
WhatsApp Agent Bot — Conversation State Machine

The heart of the bot. Routes incoming messages to the correct handler
based on the current conversation state, validates input, advances
the state, and generates reply messages.

State flow:
  WELCOME → ASK_FULLNAME → ASK_EMAIL → ASK_MOBILE → ASK_STATE →
  ASK_PINCODE → ASK_EXPERIENCE → ASK_SEGMENTS → CONFIRM_DETAILS →
  CREATING_ACCOUNT → REGISTRATION_DONE → LOGGED_IN
"""

import logging

from ..models import WaBotSession
from .validators import (
    validate_fullname,
    extract_clean_phone,
    parse_contact_input,
    validate_state_selection,
    validate_pincode,
    validate_experience_selection,
    validate_segments_selection,
    format_segments_display,
    format_states_list,
    format_experience_list,
    format_segments_list,
)
from .post_login_handler import process_post_login_message
from . import flow_switches, liafi_flow
from .payment_service import (
    get_available_plans,
    format_plan_selection_message,
    create_plan_payment_link,
    format_payment_prompt_message,
    activate_agent_subscription_after_payment,
)

from apps.wa_agent_bot.services.message_sender import mask_phone
from apps.wa_agent_bot.services.site_url import bot_site_url

logger = logging.getLogger(__name__)


# ── Welcome / registration trigger keywords ─────────────────────────────
REGISTER_KEYWORDS = {
    "register",
    "start",
    "signup",
    "sign up",
    "join",
    "hi",
    "hello",
    "hey",
    "namaste",
    "kem cho",
    "kemcho",
    "agent",
    "chalu",
    "shuru",
    "account",
    "join now",
}
CANCEL_KEYWORDS = {
    "cancel",
    "stop",
    "exit",
    "quit",
    "bye",
    "rad",
    "bandh",
    "nathi karvu",
    "abort",
    "close",
}
BACK_KEYWORDS = {"back", "pachhu", "pacho", "piche", "prev", "previous", "go back", "<"}
RESTART_KEYWORDS = {"restart", "reset", "start over", "new"}


def _build_welcome_message():
    """Build the initial welcome message."""
    return (
        "🙏 *Welcome to Padosi Agent!*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "I'm your registration assistant. I'll help you set up your agent account in just a few steps.\n\n"
        "To get started, type *register* or *start*.\n\n"
        "_Already registered? Type your command (e.g., *help*) to continue._"
    )


def _build_registration_paused_message():
    """New chat while the admin has normal registration switched off."""
    if flow_switches.is_on(flow_switches.LIAFI):
        return (
            "🙏 *Welcome to Padosi Agent!*\n\n"
            "Attending the LIAFI General Council Meeting? Type *LIAFI* to register."
        )
    sales, _ = liafi_flow.contact_numbers()
    return (
        "🙏 *Welcome to Padosi Agent!*\n\n"
        "WhatsApp registration is paused right now. "
        f"Please call PadosiAgent Sales on {sales} and we'll help you."
    )


def _build_ask_fullname_message():
    """Message prompting for full name."""
    return (
        "👤 *Step 1 of 7 — Full Name*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Please enter your *full name* as you'd like it to appear on your profile.\n\n"
        "_Example: Rajesh Kumar Patel_\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* at any time to stop._"
    )


def _build_ask_email_message():
    """Message prompting for email."""
    return (
        "📧 *Step 2 of 7 — Email Address*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Please enter your *email address*.\n"
        "This will be your login ID.\n\n"
        "_Example: rajesh@gmail.com_\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* to stop or *back* to go to the previous step._"
    )


def _build_ask_mobile_message(whatsapp_phone=None):
    """Message prompting for mobile number."""
    quick_opt = ""
    if whatsapp_phone:
        quick_opt = (
            f"💡 *Quick Option:* Reply *yes* or *1* to use your WhatsApp number (*{whatsapp_phone}*).\n"
            "Or enter a different 10-digit mobile number.\n\n"
        )
    return (
        "📱 *Step 3 of 7 — Mobile Number*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Please enter your *10-digit mobile number*.\n\n"
        f"{quick_opt}"
        "_Example: 9876543210_\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* to stop or *back* to go to the previous step._"
    )


def _build_ask_state_message():
    """Message prompting for state selection."""
    states_list = format_states_list()
    return (
        "📍 *Step 4 of 7 — Select Your State*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Enter the *number* of your state:\n\n"
        f"{states_list}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* to stop or *back* to go to the previous step._"
    )


def _build_ask_pincode_message():
    """Message prompting for pincode."""
    return (
        "📮 *Step 5 of 7 — Area Pincode*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Please enter your *6-digit area pincode*.\n\n"
        "_Example: 380015_\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* to stop or *back* to go to the previous step._"
    )


def _build_ask_experience_message():
    """Message prompting for experience range."""
    exp_list = format_experience_list()
    return (
        "💼 *Step 6 of 7 — Experience*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Select your *experience range*:\n\n"
        f"{exp_list}\n\n"
        "Enter the *number* of your choice.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* to stop or *back* to go to the previous step._"
    )


def _build_ask_segments_message():
    """Message prompting for insurance segments."""
    seg_list = format_segments_list()
    return (
        "🏥 *Step 7 of 7 — Insurance Segments*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Select your insurance segments.\n"
        "You can choose *multiple* — separate with commas.\n\n"
        f"{seg_list}\n\n"
        "_Example: 1, 2 (for Health and Life)_\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n"
        "_Type *cancel* to stop or *back* to go to the previous step._"
    )


def _build_confirm_message(reg_data):
    """Build the confirmation summary message."""
    segments_display = format_segments_display(reg_data.get("segments", []))
    return (
        "✅ *Registration Summary*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"📛 *Name:* {reg_data.get('fullname', '')}\n"
        f"📧 *Email:* {reg_data.get('email', '')}\n"
        f"📱 *Mobile:* {reg_data.get('mobile', '')}\n"
        f"📍 *State:* {reg_data.get('state', '')}\n"
        f"📮 *Pincode:* {reg_data.get('agent_pincode', '')}\n"
        f"💼 *Experience:* {reg_data.get('experience_range', '')}\n"
        f"🏥 *Segments:* {segments_display}\n\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Is everything correct?\n\n"
        "✅ Type *yes* to confirm and create your account\n"
        "✏️ Type *edit* to start over\n"
        "❌ Type *cancel* to abort registration"
    )


def _build_cancel_message():
    """Message when registration is cancelled."""
    return (
        "❌ *Registration Cancelled*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        "Your registration has been cancelled. No data has been saved.\n\n"
        "To start again, type *register* or *start* anytime.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━"
    )


def _build_already_registered_message(email, login_url):
    """Message for already registered agents."""
    return (
        "ℹ️ *Already Registered!*\n"
        "━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"You're already registered with email: *{email}*\n\n"
        f"🔗 *Login URL:* {login_url}\n\n"
        "Type *help* to see available commands.\n\n"
        "━━━━━━━━━━━━━━━━━━━━━"
    )


def _contact_unavailable_message(site_url):
    """One reply for any taken email/mobile, so the bot never confirms who is registered."""
    return (
        "⚠️ This email or mobile can't be used here. "
        f"If it is your account, log in at {site_url}/agent-login/; otherwise enter a different one."
    )


BACK_STATE_MAP = {
    WaBotSession.STATE_ASK_EMAIL: WaBotSession.STATE_ASK_FULLNAME,
    WaBotSession.STATE_ASK_MOBILE: WaBotSession.STATE_ASK_EMAIL,
    WaBotSession.STATE_ASK_STATE: WaBotSession.STATE_ASK_MOBILE,
    WaBotSession.STATE_ASK_PINCODE: WaBotSession.STATE_ASK_STATE,
    WaBotSession.STATE_ASK_EXPERIENCE: WaBotSession.STATE_ASK_PINCODE,
    WaBotSession.STATE_ASK_SEGMENTS: WaBotSession.STATE_ASK_EXPERIENCE,
    WaBotSession.STATE_CONFIRM_DETAILS: WaBotSession.STATE_ASK_SEGMENTS,
    WaBotSession.STATE_ASK_PLAN: WaBotSession.STATE_CONFIRM_DETAILS,
    WaBotSession.STATE_AWAITING_PAYMENT: WaBotSession.STATE_ASK_PLAN,
}

# ── Prompt builders per state ───────────────────────────────────────────
STATE_PROMPTS = {
    WaBotSession.STATE_ASK_FULLNAME: _build_ask_fullname_message,
    WaBotSession.STATE_ASK_EMAIL: _build_ask_email_message,
    WaBotSession.STATE_ASK_MOBILE: _build_ask_mobile_message,
    WaBotSession.STATE_ASK_STATE: _build_ask_state_message,
    WaBotSession.STATE_ASK_PINCODE: _build_ask_pincode_message,
    WaBotSession.STATE_ASK_EXPERIENCE: _build_ask_experience_message,
    WaBotSession.STATE_ASK_SEGMENTS: _build_ask_segments_message,
    WaBotSession.STATE_ASK_PLAN: format_plan_selection_message,
}


def process_message(session, user_text):
    """
    Main entry point: process an incoming message based on the session's
    current state and return the reply text.

    Args:
        session: WaBotSession instance
        user_text: Incoming message text

    Returns:
        str: Reply message text to send back
    """
    text = user_text.strip()
    text_lower = text.lower()
    session.drop_missing_agent()
    current_state = session.state

    # Mission MDRT 2027 "Claim all Freebies" request from /LIC/MissionMDRT2027: link this number to the form.
    from .mdrt2027 import claim_from_whatsapp

    mdrt_reply = claim_from_whatsapp(session, text)
    if mdrt_reply is not None:  # "" = the auto-reply already went out
        return mdrt_reply

    # ── Deliver pending credentials if previous WhatsApp send had failed ──
    if session.is_logged_in and session.agent:
        reg_data = session.registration_data or {}
        if isinstance(reg_data, dict) and reg_data.get("pending_credentials_delivery"):
            reg_data.pop("pending_credentials_delivery", None)
            reg_data.pop(
                "temp_password", None
            )  # the retry sends a reset link, never the password (WA3)
            session.registration_data = reg_data
            session.generated_password = ""
            session.save()
            from .post_login_handler import handle_credentials

            return (
                "🎉 *Welcome back! Here are your account login details:*\n\n"
                + handle_credentials(session.agent)
            )

    # ── LIAFI keyword restarts the event flow from any step, so an old unfinished registration
    # (e.g. stuck at a payment link) can't swallow it. Registered agents keep their account flow.
    # Only the bare keyword: answers such as a branch code "LIAFI-VJA-02" must not restart it.
    # Admin-built flows (Bot Flows): only their own keywords; the bot's commands below always win.
    from . import custom_flows

    flow_reply = custom_flows.handle(session, text, text_lower)
    if flow_reply is not None:
        return flow_reply

    if not session.is_registered and liafi_flow.is_liafi_command(text_lower):
        return liafi_flow.start(session)

    # ── LIAFI event mode: a greeting from an unregistered number that is stuck in an unfinished
    # normal registration (e.g. an old payment link) starts the event flow too, like a new chat.
    if (
        not session.is_registered
        and current_state not in (WaBotSession.STATE_LIAFI, WaBotSession.STATE_LOGGED_IN)
        and text_lower in REGISTER_KEYWORDS
        and liafi_flow.event_mode_on()
    ):
        return liafi_flow.start(session)

    # ── Admin keyword auto-replies (Admin > WhatsApp > Messages) ─────
    # Only outside the registration flow, so a keyword can't swallow an answer like a name or pincode.
    if current_state in (WaBotSession.STATE_WELCOME, WaBotSession.STATE_LOGGED_IN):
        from .message_templates import match_keyword_reply

        keyword_reply = match_keyword_reply(text)
        if keyword_reply:
            return keyword_reply

    # ── Global: handle cancel at any registration state ─────────────
    if current_state not in (WaBotSession.STATE_WELCOME, WaBotSession.STATE_LOGGED_IN):
        if text_lower in CANCEL_KEYWORDS:
            session.state = WaBotSession.STATE_WELCOME
            session.registration_data = {}
            session.save()
            return _build_cancel_message()

    # ── Global: handle "back" during registration ───────────────────
    if current_state in BACK_STATE_MAP and text_lower in BACK_KEYWORDS:
        prev_state = BACK_STATE_MAP[current_state]
        session.state = prev_state
        session.save()
        prompt_fn = STATE_PROMPTS.get(prev_state)
        if prompt_fn:
            return prompt_fn()
        return _build_welcome_message()

    # ── Global: handle restart ──────────────────────────────────────
    if text_lower in RESTART_KEYWORDS and current_state != WaBotSession.STATE_LOGGED_IN:
        session.state = WaBotSession.STATE_WELCOME
        session.registration_data = {}
        session.save()
        return _build_welcome_message()

    # ── Route to state-specific handler ─────────────────────────────
    if current_state == WaBotSession.STATE_WELCOME:
        return _handle_welcome(session, text, text_lower)
    elif current_state == WaBotSession.STATE_ASK_FULLNAME:
        return _handle_ask_fullname(session, text)
    elif current_state == WaBotSession.STATE_ASK_EMAIL:
        return _handle_ask_email(session, text)
    elif current_state == WaBotSession.STATE_ASK_MOBILE:
        return _handle_ask_mobile(session, text)
    elif current_state == WaBotSession.STATE_ASK_STATE:
        return _handle_ask_state(session, text)
    elif current_state == WaBotSession.STATE_ASK_PINCODE:
        return _handle_ask_pincode(session, text)
    elif current_state == WaBotSession.STATE_ASK_EXPERIENCE:
        return _handle_ask_experience(session, text)
    elif current_state == WaBotSession.STATE_ASK_SEGMENTS:
        return _handle_ask_segments(session, text)
    elif current_state == WaBotSession.STATE_CONFIRM_DETAILS:
        return _handle_confirm(session, text, text_lower)
    elif current_state == WaBotSession.STATE_ASK_PLAN:
        return _handle_ask_plan(session, text, text_lower)
    elif current_state == WaBotSession.STATE_AWAITING_PAYMENT:
        return _handle_awaiting_payment(session, text, text_lower)
    elif current_state == WaBotSession.STATE_LOGGED_IN:
        return _handle_logged_in(session, text)
    elif current_state == WaBotSession.STATE_LIAFI:
        return liafi_flow.safe_handle(session, text, text_lower)
    else:
        # Unknown state — reset to welcome
        logger.warning(
            f"[WA-Bot] Unknown state '{current_state}' for {mask_phone(session.phone_number)}, resetting"
        )
        session.state = WaBotSession.STATE_WELCOME
        session.registration_data = {}
        session.save()
        return _build_welcome_message()


# ── State handlers ──────────────────────────────────────────────────────


def _handle_welcome(session, text, text_lower):
    """Handle messages in WELCOME state."""
    # Check if already registered
    if session.is_registered and session.agent:
        site_url = bot_site_url()
        login_url = f"{site_url}/agent-login/"

        # If they say register again, tell them they're already registered
        if text_lower in REGISTER_KEYWORDS:
            session.state = WaBotSession.STATE_LOGGED_IN
            session.is_logged_in = True
            session.save()
            return _build_already_registered_message(session.agent.email, login_url)

        # Route to post-login handler
        session.state = WaBotSession.STATE_LOGGED_IN
        session.is_logged_in = True
        session.save()
        return process_post_login_message(session.agent, text)

    # LIAFI event: the keyword starts it; while event mode is ON every new chat does.
    if liafi_flow.wants_liafi(text_lower) or liafi_flow.event_mode_on():
        return liafi_flow.start(session)

    # Admin switched normal registration off (Hub → Bot flows).
    if not flow_switches.is_on(flow_switches.REGISTRATION):
        return _build_registration_paused_message()

    # New user — check for registration keywords or greetings
    is_start_intent = text_lower in REGISTER_KEYWORDS or any(
        kw in text_lower
        for kw in (
            "register",
            "start",
            "signup",
            "sign up",
            "join",
            "hi",
            "hello",
            "hey",
            "namaste",
            "kem cho",
            "kemcho",
            "agent",
            "account",
        )
    )
    if is_start_intent:
        session.state = WaBotSession.STATE_ASK_FULLNAME
        session.registration_data = {}
        session.save()
        return _build_ask_fullname_message()

    # Unknown message from unregistered user
    return _build_welcome_message()


def _handle_ask_fullname(session, text):
    """Handle name input."""
    is_valid, result = validate_fullname(text)
    if not is_valid:
        return f"❌ {result}\n\n" + _build_ask_fullname_message()

    reg_data = session.registration_data or {}
    reg_data["fullname"] = result
    session.registration_data = reg_data
    session.state = WaBotSession.STATE_ASK_EMAIL
    session.save()
    return _build_ask_email_message()


def _handle_ask_email(session, text):
    """
    Handle email input with uniqueness check.
    Supports:
    - Standard email input (e.g. rajesh@gmail.com)
    - Combined email + mobile in any order (e.g. 6352701899parthsadhu0309@gmail.com)
    - Mobile entered by mistake at email step (saves mobile and re-prompts for email)
    """
    from apps.agents.models import Agent

    parsed = parse_contact_input(text)
    email = parsed.get("email")
    mobile = parsed.get("mobile")

    site_url = bot_site_url()
    reg_data = session.registration_data or {}

    # Case 1: Both email and mobile provided at the same time
    if email and mobile:
        if Agent.objects.filter(email=email).exists():
            return _contact_unavailable_message(site_url)
        if Agent.objects.filter(mobile=mobile).exists():
            return _contact_unavailable_message(site_url)
        reg_data["email"] = email
        reg_data["mobile"] = mobile
        session.registration_data = reg_data
        session.state = WaBotSession.STATE_ASK_STATE
        session.save()
        return (
            f"✅ *Email & Mobile Saved!*\n"
            f"📧 Email: *{email}*\n"
            f"📱 Mobile: *{mobile}*\n\n" + _build_ask_state_message()
        )

    # Case 2: Only mobile number provided at email step
    if not email and mobile:
        if Agent.objects.filter(mobile=mobile).exists():
            return _contact_unavailable_message(site_url)
        reg_data["mobile"] = mobile
        session.registration_data = reg_data
        session.save()
        return (
            f"📱 Got your mobile number: *{mobile}*.\n\n"
            "Now please enter your *email address* (e.g., rajesh@gmail.com):\n"
            "_This will be your login ID._"
        )

    # Case 3: Only email provided
    if email:
        if Agent.objects.filter(email=email).exists():
            return _contact_unavailable_message(site_url)
        reg_data["email"] = email
        session.registration_data = reg_data

        # If mobile was already saved earlier, skip Step 3 and advance directly to Step 4!
        if reg_data.get("mobile"):
            session.state = WaBotSession.STATE_ASK_STATE
            session.save()
            return f"✅ *Email Saved:* *{email}*\n\n" + _build_ask_state_message()

        session.state = WaBotSession.STATE_ASK_MOBILE
        session.save()
        clean_wa = extract_clean_phone(session.phone_number)
        return _build_ask_mobile_message(whatsapp_phone=clean_wa)

    # Case 4: Neither valid email nor valid mobile
    return (
        "❌ That doesn't look like a valid email. Please enter a valid email address (e.g., name@example.com).\n\n"
        + _build_ask_email_message()
    )


def _handle_ask_mobile(session, text):
    """
    Handle mobile number input with uniqueness check.
    Supports:
    - Standard 10-digit mobile number
    - Quick shortcut ('yes', '1', 'ha', 'same') to use session WhatsApp phone
    - Combined email + mobile or email input
    """
    from apps.agents.models import Agent

    clean_wa = extract_clean_phone(session.phone_number)
    text_lower = text.strip().lower()
    reg_data = session.registration_data or {}
    site_url = bot_site_url()

    # Quick acceptance of WhatsApp number
    if text_lower in {"yes", "y", "1", "ha", "haa", "same", "ok", "sure"} and clean_wa:
        if Agent.objects.filter(mobile=clean_wa).exists():
            return _contact_unavailable_message(site_url)
        reg_data["mobile"] = clean_wa
        session.registration_data = reg_data
        session.state = WaBotSession.STATE_ASK_STATE
        session.save()
        return _build_ask_state_message()

    parsed = parse_contact_input(text)
    email = parsed.get("email")
    mobile = parsed.get("mobile")

    # If email provided, check uniqueness and update email
    if email:
        if Agent.objects.filter(email=email).exists():
            return _contact_unavailable_message(site_url)
        reg_data["email"] = email

    # If mobile is provided
    if mobile:
        if Agent.objects.filter(mobile=mobile).exists():
            return _contact_unavailable_message(site_url)
        reg_data["mobile"] = mobile
        session.registration_data = reg_data
        session.state = WaBotSession.STATE_ASK_STATE
        session.save()
        return _build_ask_state_message()

    # If only email was provided but no mobile yet
    if email and not mobile and not reg_data.get("mobile"):
        session.registration_data = reg_data
        session.save()
        return f"📧 Email updated to *{email}*.\n\n" + _build_ask_mobile_message(
            whatsapp_phone=clean_wa
        )

    # Invalid input
    return (
        "❌ Please enter a valid 10-digit mobile number.\n\n"
        + _build_ask_mobile_message(whatsapp_phone=clean_wa)
    )


def _handle_ask_state(session, text):
    """Handle state selection."""
    is_valid, result = validate_state_selection(text)
    if not is_valid:
        return f"❌ {result}\n\n" + _build_ask_state_message()

    reg_data = session.registration_data or {}
    reg_data["state"] = result
    session.registration_data = reg_data
    session.state = WaBotSession.STATE_ASK_PINCODE
    session.save()
    return _build_ask_pincode_message()


def _handle_ask_pincode(session, text):
    """Handle pincode input."""
    is_valid, result = validate_pincode(text)
    if not is_valid:
        return f"❌ {result}\n\n" + _build_ask_pincode_message()

    reg_data = session.registration_data or {}
    reg_data["agent_pincode"] = result
    session.registration_data = reg_data
    session.state = WaBotSession.STATE_ASK_EXPERIENCE
    session.save()
    return _build_ask_experience_message()


def _handle_ask_experience(session, text):
    """Handle experience range selection."""
    is_valid, result = validate_experience_selection(text)
    if not is_valid:
        return f"❌ {result}\n\n" + _build_ask_experience_message()

    reg_data = session.registration_data or {}
    reg_data["experience_range"] = result
    session.registration_data = reg_data
    session.state = WaBotSession.STATE_ASK_SEGMENTS
    session.save()
    return _build_ask_segments_message()


def _handle_ask_segments(session, text):
    """Handle insurance segments selection."""
    is_valid, result = validate_segments_selection(text)
    if not is_valid:
        return f"❌ {result}\n\n" + _build_ask_segments_message()

    reg_data = session.registration_data or {}
    reg_data["segments"] = result
    session.registration_data = reg_data
    session.state = WaBotSession.STATE_CONFIRM_DETAILS
    session.save()
    return _build_confirm_message(reg_data)


def _handle_confirm(session, text, text_lower):
    """Handle confirmation of registration details."""
    confirm_yes = {
        "yes",
        "y",
        "confirm",
        "ok",
        "okay",
        "done",
        "ha",
        "haa",
        "han",
        "haan",
        "sachu",
        "sachu che",
        "right",
        "sure",
        "correct",
        "yep",
        "yeah",
        "perfect",
        "1",
        "continue",
        "next",
        "proceed",
        "👍",
        "👌",
    }
    confirm_edit = {
        "edit",
        "change",
        "modify",
        "badlo",
        "update",
        "start over",
        "restart",
        "2",
    }

    if text_lower in confirm_yes:
        # ── Advance to Plan Selection ───────────────────────────────
        session.state = WaBotSession.STATE_ASK_PLAN
        session.save()
        return "✅ *Details Confirmed!*\n\n" + format_plan_selection_message()

    elif text_lower in confirm_edit:
        session.state = WaBotSession.STATE_ASK_FULLNAME
        session.registration_data = {}
        session.save()
        return "✏️ Let's start over.\n\n" + _build_ask_fullname_message()

    elif text_lower in CANCEL_KEYWORDS:
        session.state = WaBotSession.STATE_WELCOME
        session.registration_data = {}
        session.save()
        return _build_cancel_message()

    else:
        return (
            "Please reply with:\n\n"
            "✅ *yes* — to confirm and choose your plan\n"
            "✏️ *edit* — to change your details\n"
            "❌ *cancel* — to abort registration"
        )


def _handle_ask_plan(session, text, text_lower):
    """Handle plan selection (1: Digital Presence / Starter, 2: Professional Presence)."""
    plan_key = None

    starter_synonyms = (
        "1",
        "starter",
        "starter plan",
        "digital",
        "digital presence",
        "plan 1",
        "plan1",
        "first",
        "first plan",
        "1st",
        "basic",
    )
    prof_synonyms = (
        "2",
        "professional",
        "pro",
        "professional plan",
        "professional presence",
        "plan 2",
        "plan2",
        "second",
        "second plan",
        "2nd",
    )

    plans = get_available_plans()
    if "starter" not in plans:  # growth plans are live: pick by number or name
        for i, p in enumerate(plans.values(), 1):
            name = p["name"].lower()
            if text_lower in (str(i), f"plan {i}", f"plan{i}", name, f"{name} plan"):
                plan_key = p["key"]
                break
    elif text_lower in starter_synonyms:
        plan_key = "starter"
    elif text_lower in prof_synonyms:
        plan_key = "professional"
    if not plan_key and text_lower in ("edit", "change", "modify"):
        session.state = WaBotSession.STATE_ASK_FULLNAME
        session.registration_data = {}
        session.save()
        return "✏️ Let's start over.\n\n" + _build_ask_fullname_message()

    if not plan_key and "starter" not in plans:
        return "❌ Invalid option.\n\n" + format_plan_selection_message()
    if not plan_key:
        starter_name = plans.get("starter", {}).get("name", "Digital Presence")
        prof_name = plans.get("professional", {}).get("name", "Professional Presence")
        return (
            "❌ Invalid option. Please select your plan by replying with:\n\n"
            f"1️⃣ *1* — {starter_name}\n"
            f"2️⃣ *2* — {prof_name}\n\n"
            "_(Or reply *back* to review your details)_"
        )

    # Generate payment link and save pending agent
    payment_info = create_plan_payment_link(session, plan_key)
    if payment_info.get("error") == "plan_unavailable":
        return (
            "⚠️ Sorry, that plan is no longer available. Please choose again.\n\n"
            + format_plan_selection_message()
        )
    if not payment_info.get("success", True):
        reg_data = session.registration_data or {}
        reg_data.pop("email", None)
        session.registration_data = reg_data
        session.state = WaBotSession.STATE_ASK_EMAIL
        session.save()
        return _contact_unavailable_message(bot_site_url())

    # Move to awaiting payment
    session.state = WaBotSession.STATE_AWAITING_PAYMENT
    session.save()

    return format_payment_prompt_message(payment_info)


def _handle_awaiting_payment(session, text, text_lower):
    """Handle messages while waiting for payment completion."""
    # Allow switching plans
    if text_lower in ("change", "change plan", "plan", "switch"):
        session.state = WaBotSession.STATE_ASK_PLAN
        session.save()
        return format_plan_selection_message()

    # Check if payment was completed in background (e.g. via webhook) or poll Razorpay
    reg_data = session.registration_data or {}
    sub_id = reg_data.get("subscription_id")
    if sub_id:
        try:
            from apps.agents.models import AgentSubscription

            sub = AgentSubscription.objects.filter(pk=sub_id).first()
            if sub:
                # Active fallback: check Razorpay payment link status directly
                if sub.payment_status != "completed":
                    plink_id = reg_data.get("payment_link_id") or sub.razorpay_order_id
                    if plink_id:
                        try:
                            from apps.agents.services.razorpay_checkout import (
                                razorpay_client,
                            )

                            client = razorpay_client()
                            if client:
                                from .payment_service import payment_link_paid_in_full

                                link_data = client.payment_link.fetch(plink_id)
                                if payment_link_paid_in_full(link_data, sub):
                                    paid = (link_data.get("payments") or [{}])[0]
                                    activate_agent_subscription_after_payment(
                                        sub.id, payment_id=paid.get("payment_id")
                                    )
                                    sub.refresh_from_db()
                        except Exception as rz_err:
                            logger.debug(f"[WA-Bot] Razorpay link poll error: {rz_err}")

                if sub.payment_status == "completed":
                    session.state = WaBotSession.STATE_LOGGED_IN
                    session.is_registered = True
                    session.is_logged_in = True
                    session.save()
                    site_url = bot_site_url()
                    login_url = f"{site_url}/agent-login/"
                    reset_url = f"{site_url}/password-reset/"
                    return (
                        f"🎉 *Payment Received, {session.agent.fullname if session.agent else 'Agent'}!* 🚀\n\n"
                        f"⏳ *Account Status:* Pending Admin Approval\n"
                        f"Your payment was confirmed and your registration is submitted for admin review. Once approved by our team, your public profile and digital visiting card will go LIVE!\n\n"
                        f"🔑 *Your Portal Login:*\n"
                        f"━━━━━━━━━━━━━━━━━━━━━\n"
                        f"🌐 *Login URL:* {login_url}\n"
                        f"📧 *Email / User ID:* {session.agent.email if session.agent else reg_data.get('email')}\n"
                        f"🔒 *Set your password:* {reset_url}\n"  # audit WA2: don't send credentials over WhatsApp
                        f"📦 *Selected Plan:* {sub.selected_plan}\n\n"
                        f"━━━━━━━━━━━━━━━━━━━━━\n"
                        f"👉 You can log in now to review your profile, or type *status* to check approval progress."
                    )
        except Exception as e:
            logger.error(f"[WA-Bot] Error checking payment status: {e}")

    payment_link = reg_data.get("payment_link", "")
    plan_name = reg_data.get("plan_name", "Membership Plan")
    total = reg_data.get("plan_total", "")

    return (
        f"⏳ *Payment is Pending for {plan_name}*\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"Amount: ₹{total}\n\n"
        f"👉 *Complete payment securely here:*\n"
        f"{payment_link}\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━\n"
        f"Once payment is completed, your account will be activated instantly!\n\n"
        f"_Type *change* to select a different plan or *cancel* to abort._"
    )


def _handle_logged_in(session, text):
    """Handle messages from logged-in/registered agents."""
    if not session.agent:
        # Edge case: session says logged in but no agent linked
        session.state = WaBotSession.STATE_WELCOME
        session.is_registered = False
        session.is_logged_in = False
        session.save()
        return _build_welcome_message()

    return process_post_login_message(session.agent, text)
