"""
WhatsApp Agent Bot — Message Sender

Sends WhatsApp messages by calling the OpenWA REST API.
All outgoing messages go through this module for consistent
error handling, logging, and rate control.
"""

import logging
import re
import requests
from requests.exceptions import RequestException

# "Password: `xxx`" or "Password: xxx" lines are redacted before logging (audit WA3).
_PASSWORD_LINE_RE = re.compile(r"(?im)^(.*?password[^\n:]*:\s*)(?:`[^`\n]+`|\S+).*$")


def _redact(text):
    if not text:
        return text
    return _PASSWORD_LINE_RE.sub(r"\1[redacted]", text)


logger = logging.getLogger(__name__)


def mask_phone(phone):
    """'******3210': log lines keep only the last 4 digits (audit WA16)."""
    digits = "".join(c for c in str(phone or "") if c.isdigit())
    return "******" + digits[-4:] if digits else ""


def mask_email(email):
    """'ab***@domain' for log lines (audit WA16)."""
    local, _, domain = str(email or "").partition("@")
    return f"{local[:2]}***@{domain}" if domain else "***"


from apps.wa_agent_bot.services.openwa_admin_service import get_openwa_config


def _get_config():
    """Read OpenWA connection settings from DB SiteSetting or environment."""
    return get_openwa_config()


def _build_headers(api_key):
    """Build request headers with optional API key auth."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if api_key:
        headers["X-API-Key"] = api_key
    return headers


def _format_chat_id(phone_number):
    """
    Convert a phone number to WhatsApp chat ID format.
    Input: '919876543210' or '9876543210'
    Output: '919876543210@c.us'
    """
    # Strip any non-digit characters
    digits = "".join(c for c in phone_number if c.isdigit())
    # Add country code if not present
    if len(digits) == 10:
        digits = "91" + digits
    # Ensure @c.us suffix
    if not digits.endswith("@c.us"):
        digits = digits + "@c.us"
    return digits


def _log_outbound(phone_number, text, category, session, result):
    """Record every outbound attempt (sent or failed) for the admin WhatsApp logs. Never raises."""
    try:
        from apps.wa_agent_bot.models import WaBotSession, WaBotMessageLog

        digits = "".join(c for c in str(phone_number) if c.isdigit())
        if session is None and digits:
            session = (
                WaBotSession.objects.filter(phone_number=digits)
                .only("id", "state")
                .first()
            )
        WaBotMessageLog.objects.create(
            session=session,
            phone_number=digits[:20],
            direction=WaBotMessageLog.DIRECTION_OUT,
            category=category,
            status=WaBotMessageLog.STATUS_SENT
            if result.get("success")
            else WaBotMessageLog.STATUS_FAILED,
            error=(result.get("error") or "")[:500],
            content=_redact(text)[:5000],  # audit WA3: don't log passwords
            state_at_time=getattr(session, "state", "") or "",
        )
    except Exception as e:
        logger.error(f"[WA-Bot] Could not write message log for {mask_phone(phone_number)}: {e}")


# ── Buttons, lists and forms (official WhatsApp Cloud API numbers) ──────
# A reply is still a str, so the bot logic, logs and tests keep working; `interactive` rides along.
# Numbers that cannot send them (WhatsApp Web / Baileys) get the same text, menu numbers included.
INTERACTIVE_BODY_MAX = 1024  # Meta's limit for the body of a button / list / form message


class RichReply(str):
    interactive = None

    def __new__(cls, text, interactive=None):
        obj = super().__new__(cls, text)
        obj.interactive = interactive
        return obj


# "1️⃣ Register", "1. English", "👉 Reply 1, 2 or 3": the typed-reply menu that buttons replace.
_MENU_LINE = re.compile(r"^\s*(\d\ufe0f?\u20e3|\d+[.)]\s|\U0001f449)")


def _without_menu(text):
    """`text` minus its numbered menu and reply hint: the body shown above the buttons."""
    kept = "\n".join(line for line in text.splitlines() if not _MENU_LINE.match(line))
    return re.sub(r"\n{3,}", "\n\n", kept).strip() or "\U0001f447"


def with_choices(text, choices, button="Choose", body=None, image=None):
    """`text` plus tap-able choices: up to 3 → reply buttons, more → a list (max 10).
    choices: (id, title) or (id, title, description); the id is what the bot receives, like a typed reply."""
    body = body or _without_menu(text)  # `text` keeps the menu for numbers that cannot show buttons
    if not choices or len(body) > INTERACTIVE_BODY_MAX:
        return text
    if len(choices) <= 3:
        interactive = {
            "type": "button",
            # Picture above the text (reply buttons only: WhatsApp lists take no image).
            **({"header": {"type": "image", "image": {"link": image}}} if image else {}),
            "body": {"text": body},
            "action": {"buttons": [{"type": "reply", "reply": {"id": c[0], "title": c[1][:20]}} for c in choices]},
        }
    else:
        rows = [
            {"id": c[0], "title": c[1][:24], **({"description": c[2][:72]} if len(c) > 2 and c[2] else {})}
            for c in choices[:10]
        ]
        interactive = {
            "type": "list",
            "body": {"text": body},
            "action": {"button": button[:20], "sections": [{"title": button[:24], "rows": rows}]},
        }
    return RichReply(text, interactive)


def with_intro(intro, reply):
    """`intro` above `reply`, keeping the reply's buttons, list or form (plain `+` would drop them)."""
    text = f"{intro}\n\n{reply}"
    interactive = getattr(reply, "interactive", None)
    if not interactive:
        return text
    body = f"{intro}\n\n{interactive['body']['text']}"
    if len(body) > INTERACTIVE_BODY_MAX:
        return text
    return RichReply(text, {**interactive, "body": {"text": body}})


def with_form(text, flow_id, body, button, token="padosi"):
    """A WhatsApp Form (Meta Flow) opening on its first screen; `text` is the typed-answers fallback."""
    if not flow_id or len(body) > INTERACTIVE_BODY_MAX:
        return text
    return RichReply(text, {
        "type": "flow",
        "body": {"text": body},
        "action": {
            "name": "flow",
            "parameters": {
                "flow_message_version": "3",
                "flow_token": token,
                "flow_id": str(flow_id),
                "flow_cta": button[:20],
                "flow_action": "navigate",
                "flow_action_payload": {"screen": "SCREEN_A"},  # OpenWA names form screens SCREEN_A, SCREEN_B, ...
            },
        },
    })


def _send_interactive(phone_number, interactive):
    config = _get_config()
    if not config["base_url"] or not config["session_id"]:
        return {"success": False, "error": "OpenWA Server URL / Session ID not configured"}
    base = config["base_url"].rstrip("/")
    if not base.endswith("/api"):
        base = f"{base}/api"
    try:
        response = requests.post(
            f"{base}/sessions/{config['session_id']}/messages/send-interactive",
            json={"chatId": _format_chat_id(phone_number), "interactive": interactive},
            headers=_build_headers(config["api_key"]),
            timeout=30,
        )
    except RequestException as e:
        return {"success": False, "error": f"Network error: {e}"}
    if response.status_code in (200, 201):
        return {"success": True, "data": response.json() if response.text else {}}
    return {"success": False, "error": f"OpenWA API error: HTTP {response.status_code} — {response.text[:200]}"}


def send_text_message(phone_number, text, category="bot", session=None):
    """
    Send a text message to a WhatsApp number via OpenWA API and log the attempt.

    Args:
        phone_number: Phone number (e.g., '919876543210')
        text: Message text (supports WhatsApp formatting: *bold*, _italic_)
        category: WaBotMessageLog category ('bot', 'lead_alert', 'approval', ...)
        session: WaBotSession to link the log to (looked up by phone when omitted)

    Returns:
        dict with 'success' (bool) and 'data' or 'error' keys
    """
    interactive = getattr(text, "interactive", None)
    result = _send_interactive(phone_number, interactive) if interactive else None
    if result and not result["success"]:
        logger.warning(f"[WA-Bot] Buttons/form not sent to {mask_phone(phone_number)}, sending text: {result['error']}")
        try:  # shown in Hub → Connection & diagnostics, with WhatsApp's reason
            from . import webhook_trace

            webhook_trace.record(webhook_trace.BUTTONS_FAILED, f"Sent as plain text: {result['error'][:200]}",
                                 phone_number, str(text)[:60])
        except Exception:
            pass
    if not (result and result["success"]):
        image = ((interactive or {}).get("header") or {}).get("image", {}).get("link")
        if image:  # the picture still goes, as its own message, before the text
            send_image_message(phone_number, image, "", category=category, session=session)
        result = _send(phone_number, str(text))
    _log_outbound(phone_number, text, category, session, result)
    return result


def _send(phone_number, text):
    config = _get_config()
    if not config["base_url"] or not config["session_id"]:
        return {
            "success": False,
            "error": "OpenWA Server URL / Session ID not configured",
        }
    chat_id = _format_chat_id(phone_number)
    base = config["base_url"].rstrip("/")
    if not base.endswith("/api"):
        base = f"{base}/api"
    url = f"{base}/sessions/{config['session_id']}/messages/send-text"

    payload = {
        "chatId": chat_id,
        "text": text,
    }
    # OpenWA >= 0.14 on the Baileys engine sends links without the preview card unless asked.
    if "http://" in text or "https://" in text:
        payload["linkPreview"] = True

    try:
        response = requests.post(
            url,
            json=payload,
            headers=_build_headers(config["api_key"]),
            timeout=30,
        )
        if response.status_code == 400 and "linkPreview" in payload:
            # Older OpenWA rejects the unknown field: send the plain text instead of failing.
            logger.warning(
                f"[WA-Bot] linkPreview rejected ({response.text[:120]}); resending without it"
            )
            payload.pop("linkPreview")
            response = requests.post(
                url,
                json=payload,
                headers=_build_headers(config["api_key"]),
                timeout=30,
            )

        if response.status_code in (200, 201):
            logger.info(f"[WA-Bot] Message sent to {mask_phone(phone_number)} (len={len(text)})")
            return {"success": True, "data": response.json() if response.text else {}}
        else:
            error_msg = f"OpenWA API error: HTTP {response.status_code}"
            try:
                error_data = response.json()
                error_msg += f" — {error_data.get('message', response.text[:200])}"
            except Exception:
                error_msg += f" — {response.text[:200]}"
            logger.error(
                f"[WA-Bot] Failed to send message to {mask_phone(phone_number)}: {error_msg}"
            )
            return {"success": False, "error": error_msg}

    except RequestException as e:
        error_msg = f"Network error sending to {phone_number}: {str(e)}"
        logger.error(f"[WA-Bot] Network error sending to {mask_phone(phone_number)}: {e}")
        return {"success": False, "error": error_msg}
    except Exception as e:
        error_msg = f"Unexpected error sending to {phone_number}: {str(e)}"
        logger.error(f"[WA-Bot] Unexpected error sending to {mask_phone(phone_number)}: {e}")
        return {"success": False, "error": error_msg}


CAPTION_MAX = 1024  # WhatsApp/OpenWA limit for a photo caption


def send_document_message(phone_number, file_path, filename, caption="", category="bot", session=None):
    """A file (e.g. the invoice PDF) as a WhatsApp document. The bytes are sent, not a link, so the
    file never needs a public URL."""
    import base64
    import mimetypes

    config = _get_config()
    if not config["base_url"] or not config["session_id"]:
        result = {"success": False, "error": "OpenWA Server URL / Session ID not configured"}
    else:
        base = config["base_url"].rstrip("/")
        base = base if base.endswith("/api") else f"{base}/api"
        try:
            with open(file_path, "rb") as f:
                data = base64.b64encode(f.read()).decode("ascii")
            response = requests.post(
                f"{base}/sessions/{config['session_id']}/messages/send-document",
                json={
                    "chatId": _format_chat_id(phone_number),
                    "base64": data,
                    "mimetype": mimetypes.guess_type(filename)[0] or "application/octet-stream",
                    "filename": filename,
                    "caption": caption[:CAPTION_MAX],
                },
                headers=_build_headers(config["api_key"]),
                timeout=60,
            )
            result = (
                {"success": True}
                if response.status_code in (200, 201)
                else {"success": False, "error": f"OpenWA API error (send-document): HTTP {response.status_code} — {response.text[:200]}"}
            )
        except (OSError, RequestException) as e:
            result = {"success": False, "error": f"Could not send {filename}: {e}"}
    _log_outbound(phone_number, f"[Document] {filename}" + (f"\n{caption}" if caption else ""), category, session, result)
    return result


def send_contact_message(phone_number, name, number, category="bot", session=None):
    """A contact card (vCard): the agent saves the number in one tap."""
    config = _get_config()
    if not config["base_url"] or not config["session_id"]:
        result = {"success": False, "error": "OpenWA Server URL / Session ID not configured"}
    else:
        base = config["base_url"].rstrip("/")
        base = base if base.endswith("/api") else f"{base}/api"
        try:
            response = requests.post(
                f"{base}/sessions/{config['session_id']}/messages/send-contact",
                json={"chatId": _format_chat_id(phone_number), "contactName": name, "contactNumber": number},
                headers=_build_headers(config["api_key"]),
                timeout=30,
            )
            result = (
                {"success": True}
                if response.status_code in (200, 201)
                else {"success": False, "error": f"OpenWA API error (send-contact): HTTP {response.status_code} — {response.text[:200]}"}
            )
        except RequestException as e:
            result = {"success": False, "error": f"Network error sending contact: {e}"}
    _log_outbound(phone_number, f"[Contact card] {name}: {number}", category, session, result)
    return result


def send_image_message(phone_number, image_url, caption, category="bot", session=None):
    """
    Send a photo (fetched by OpenWA from image_url) with a caption, and log it like a text message.
    Used for broadcasts so the agent's profile card always shows, whatever the engine does with link previews.
    """
    result = _send_image(phone_number, image_url, caption)
    _log_outbound(phone_number, caption, category, session, result)
    return result


def _send_image(phone_number, image_url, caption):
    config = _get_config()
    if not config["base_url"] or not config["session_id"]:
        return {
            "success": False,
            "error": "OpenWA Server URL / Session ID not configured",
        }
    base = config["base_url"].rstrip("/")
    if not base.endswith("/api"):
        base = f"{base}/api"
    url = f"{base}/sessions/{config['session_id']}/messages/send-image"
    payload = {
        "chatId": _format_chat_id(phone_number),
        "url": image_url,
        "caption": caption[:CAPTION_MAX],
    }
    try:
        response = requests.post(
            url, json=payload, headers=_build_headers(config["api_key"]), timeout=60
        )
    except RequestException as e:
        logger.error(f"[WA-Bot] Network error sending image to {mask_phone(phone_number)}: {e}")
        return {"success": False, "error": f"Network error sending image: {e}"}
    if response.status_code in (200, 201):
        logger.info(f"[WA-Bot] Image sent to {mask_phone(phone_number)}")
        return {"success": True, "data": response.json() if response.text else {}}
    error = f"OpenWA API error (send-image): HTTP {response.status_code} — {response.text[:200]}"
    logger.error(f"[WA-Bot] Failed to send image to {mask_phone(phone_number)}: {error}")
    return {"success": False, "error": error, "status_code": response.status_code}
