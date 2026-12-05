"""SMTP relay for Artha: Artha's host (Render's free tier) blocks SMTP ports, so our server sends for it.

Artha posts one email, or only a login check, with the customer's own SMTP settings over HTTPS. We log in to
that mail server and send it; nothing is stored here. Only Artha may call this (shared token), and only public
mail servers on mail ports are reached, so the relay cannot be used to probe our own network.
Every failure answers a message written for the admin who connects the mailbox.
"""

import hmac
import ipaddress
import json
import logging
import re
import smtplib
import socket
import ssl
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.agents.services.artha_client import _setting

logger = logging.getLogger(__name__)

TOKEN_NAME = "ARTHA_MAIL_RELAY_TOKEN"
MAIL_PORTS = frozenset({25, 465, 587, 2525})
TIMEOUT = 20
HOST_RE = re.compile(r"^[a-z0-9.-]{3,253}$", re.I)
EMAIL_RE = re.compile(r"^[^\s@<>\"]+@[^\s@<>\"]+\.[a-z]{2,}$", re.I)
MAX_TEXT = 100_000


class RelayError(Exception):
    """A reason the email could not go out, in words for people."""


def _text(data, key, longest, required=True):
    value = data.get(key)
    value = value.strip() if isinstance(value, str) else ""
    if "\r" in value or "\n" in value:
        raise RelayError(f"{key} must be on one line.")
    if required and not value:
        raise RelayError(f"Missing {key}.")
    return value[:longest]


def _email(data, key):
    value = _text(data, key, 200)
    if not EMAIL_RE.match(value):
        raise RelayError(f"{key} is not an email address: {value}")
    return value


def clean_smtp(data):
    if not isinstance(data, dict):
        raise RelayError("Missing the mail server settings.")
    host = _text(data, "host", 253).lower()
    if not HOST_RE.match(host):
        raise RelayError(
            f"Mail server must be a name like smtp.gmail.com, not {host!r}."
        )
    try:
        port = int(data.get("port") or 587)
    except (TypeError, ValueError):
        port = 0
    if port not in MAIL_PORTS:
        raise RelayError(
            f"Port must be a mail port: {', '.join(map(str, sorted(MAIL_PORTS)))} (Gmail: 587 or 465)."
        )
    return {
        "host": host,
        "port": port,
        "username": _text(data, "username", 200),
        "password": _text(data, "password", 200),
        "fromAddress": _email(data, "fromAddress"),
        "fromName": _text(data, "fromName", 100, required=False),
    }


def clean_mail(data):
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        raise RelayError("The email has no text.")
    return {
        "to": _email(data, "to"),
        "subject": _text(data, "subject", 300),
        "text": text[:MAX_TEXT],
    }


def _check_public(host, port):
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise RelayError(
            f"Mail server {host} was not found. Check the server name (Gmail: smtp.gmail.com)."
        )
    if any(not ipaddress.ip_address(info[4][0]).is_global for info in infos):
        raise RelayError(f"{host} is not a public mail server.")


def _login(smtp):
    host, port = smtp["host"], smtp["port"]
    _check_public(host, port)
    context = ssl.create_default_context()
    if port == 465:
        server = smtplib.SMTP_SSL(host, port, timeout=TIMEOUT, context=context)
    else:
        server = smtplib.SMTP(host, port, timeout=TIMEOUT)
    try:
        if port != 465:
            server.ehlo()
            if not server.has_extn("starttls"):
                raise RelayError(
                    f"{host}:{port} offers no encrypted connection, so the password was not sent. Use port 587 or 465."
                )
            server.starttls(context=context)
            server.ehlo()
        server.login(smtp["username"], smtp["password"])
    except BaseException:
        server.close()
        raise
    return server


def deliver(smtp, mail=None):
    """Logs in to the mail server and sends mail (or only checks the login). Returns the Message-ID or ""."""
    host, port = smtp["host"], smtp["port"]
    try:
        server = _login(smtp)
        try:
            if not mail:
                return ""
            msg = EmailMessage()
            msg["From"] = (
                formataddr((smtp["fromName"], smtp["fromAddress"]))
                if smtp["fromName"]
                else smtp["fromAddress"]
            )
            msg["To"] = mail["to"]
            msg["Subject"] = mail["subject"]
            msg["Message-ID"] = make_msgid(domain=smtp["fromAddress"].rsplit("@", 1)[1])
            msg.set_content(mail["text"])
            server.send_message(msg)
            return msg["Message-ID"]
        finally:
            server.close()
    except RelayError:
        raise
    except smtplib.SMTPAuthenticationError as exc:
        raise RelayError(
            f"{host} refused the login (code {exc.smtp_code}). Check the email and password. Gmail needs an "
            "app password (turn on 2-step verification first), not the normal password."
        )
    except smtplib.SMTPSenderRefused:
        raise RelayError(
            f"{host} refused the From address {smtp['fromAddress']}: use the mailbox you log in with."
        )
    except smtplib.SMTPRecipientsRefused:
        raise RelayError(
            f"{host} refused the recipient {mail['to'] if mail else ''}: the address may not exist."
        )
    except (socket.timeout, TimeoutError):
        raise RelayError(
            f"No answer from {host}:{port} within {TIMEOUT} s. PadosiAgent's hosting may block this port: "
            "try the other port (465 or 587), or ask the hosting to allow outgoing mail."
        )
    except ConnectionRefusedError:
        raise RelayError(
            f"{host} refused the connection on port {port}. Check the port (Gmail: 587 or 465)."
        )
    except ssl.SSLError as exc:
        raise RelayError(
            f"Secure connection to {host}:{port} failed ({exc.reason or exc}). Gmail: 587 or 465."
        )
    except smtplib.SMTPException as exc:
        raise RelayError(f"{host} stopped the email: {exc}")
    except OSError as exc:
        raise RelayError(f"Could not connect to {host}:{port}: {exc.strerror or exc}")


@csrf_exempt
@require_POST
def artha_mail_relay(request):
    token = _setting(TOKEN_NAME)
    given = request.headers.get("X-Relay-Token", "")
    if not token or not hmac.compare_digest(given.encode(), token.encode()):
        return JsonResponse(
            {
                "success": False,
                "message": f"Mail relay refused the token: set the same {TOKEN_NAME} on PadosiAgent and SMTP_RELAY_TOKEN on Artha.",
            },
            status=403,
        )
    try:
        data = json.loads(request.body or b"{}")
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return JsonResponse(
            {"success": False, "message": "Mail relay got a broken request."},
            status=400,
        )
    try:
        smtp = clean_smtp(data.get("smtp"))
        mail = None if data.get("verifyOnly") is True else clean_mail(data)
        message_id = deliver(smtp, mail)
    except RelayError as exc:
        logger.warning("[MailRelay] %s", exc)
        return JsonResponse({"success": False, "message": str(exc)}, status=400)
    if mail is None:
        return JsonResponse(
            {"success": True, "message": f"Logged in to {smtp['host']}"}
        )
    return JsonResponse({"success": True, "messageId": message_id})
