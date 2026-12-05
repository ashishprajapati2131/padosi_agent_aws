"""Artha (AI workforce) partner API client.

PadosiAgent is an Artha partner: it creates one Artha customer per insurance agent and hires
AI agents for them, paid from Padosi's Artha wallet. Partner calls use the partner key; each
hire's own key is kept encrypted by artha_keys.py and used only for that agent's desk.

Config from the environment only (the key is a wallet credential, never put it in SiteSetting):
  ARTHA_BASE_URL     default http://localhost:2785
  ARTHA_PARTNER_KEY  the partner API key
"""

import io
import logging
import os
from pathlib import Path

import requests
from django.core.cache import cache
from dotenv.parser import parse_stream
from requests.exceptions import RequestException, Timeout

logger = logging.getLogger(__name__)

TIMEOUT = 15
# One pooled HTTPS connection per worker instead of a new TLS handshake on every call.
_http = requests.Session()
# A few timeouts in a minute mean Artha is down: answer at once for a while instead of holding a
# web worker for TIMEOUT on every request (few workers on this host; they would all be stuck).
OUTAGE_KEY = "artha:outage"
FAILURES_KEY = "artha:failures"
OUTAGE_AFTER = 3
OUTAGE_SECONDS = 30

# Padosi AI agent name -> Artha agent id.
AGENT_MAP = {
    "kriti": "google",
    "vaani": "calling",
    "saarthi": "whatsapp",
    "meera": "social",
    "arjun": "sales",
    "smriti": "crm",
    "team": "team",
}
ARTHA_AGENT_IDS = frozenset(AGENT_MAP.values())
ARTHA_SOURCES = frozenset({"purchase", "growth_plan", "admin"})
PADOSI_NAME_BY_ARTHA_ID = {v: k for k, v in AGENT_MAP.items()}


class ArthaError(Exception):
    """An Artha call failed. status is the HTTP status (None when Artha was unreachable)."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body if isinstance(body, dict) else {}


ENV_NAMES = ("ARTHA_BASE_URL", "ARTHA_PARTNER_KEY")


def env_files():
    """The .env files settings.py loads at start-up, in the same order (the project's own file wins)."""
    from django.conf import settings

    base = Path(settings.BASE_DIR)
    return [base.parent / ".env", base / ".env"]


def _read_env_file(path):
    """[(name, value, line)] and the lines that could not be read. Handles a Notepad BOM and UTF-16."""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        return [], ["the file is not UTF-8 or UTF-16 text"]
    found, bad = [], []
    for b in parse_stream(io.StringIO(text)):
        if b.error:
            bad.append(f"line {b.original.line}")
        elif b.key:
            found.append((b.key.strip(), (b.value or "").strip(), b.original.line))
    return found, bad


def _from_env_files(name):
    """The last non-empty value of `name` in the .env files, read now (not at start-up)."""
    value = ""
    for path in env_files():
        if not path.is_file():
            continue
        try:
            found, _ = _read_env_file(path)
        except OSError:
            continue
        for key, val, _line in found:
            if key == name and val:
                value = val
    return value


def _setting(name):
    # The server reads .env only when it starts. A key added afterwards, a worker that survived the
    # restart, or an empty duplicate line (e.g. copied from .env.example) would otherwise keep the
    # partner key "not set" although the file has it.
    return (os.environ.get(name) or "").strip() or _from_env_files(name)


def get_config():
    base = (_setting("ARTHA_BASE_URL") or "http://localhost:2785").rstrip("/")
    if not base.endswith("/api"):
        base = f"{base}/api"
    return {"base_url": base, "partner_key": _setting("ARTHA_PARTNER_KEY")}


def _mask(value):
    return f"…{value[-4:]} ({len(value)} characters)" if len(value) > 8 else f"{len(value)} characters"


def env_diagnostics():
    """What this server sees for the Artha settings, for the admin page. Never includes a key itself."""
    files = []
    for path in env_files():
        info = {"path": str(path), "exists": path.is_file(), "entries": [], "unreadable": []}
        if info["exists"]:
            try:
                found, bad = _read_env_file(path)
            except OSError as exc:
                found, bad = [], [f"cannot open: {exc.strerror}"]
            info["unreadable"] = bad
            for key, val, line in found:
                if key in ENV_NAMES:
                    shown = val if key == "ARTHA_BASE_URL" else _mask(val)
                    info["entries"].append({"name": key, "line": line, "value": shown if val else "EMPTY"})
        files.append(info)
    running = {name: bool((os.environ.get(name) or "").strip()) for name in ENV_NAMES}
    in_files = {name: bool(_from_env_files(name)) for name in ENV_NAMES}
    return {
        "files": files,
        "running": running,
        "in_files": in_files,
        # In a .env file but not in the running server: it was added after the last full restart.
        "restart_needed": any(in_files[n] and not running[n] for n in ENV_NAMES),
    }


def is_configured():
    return bool(get_config()["partner_key"])


def _request(method, path, params=None, json=None, auth=True, agent_key=None):
    """Partner API call, or with agent_key a call to that hired agent's own API (outside ai-workforce/)."""
    cfg = get_config()
    headers = {"Accept": "application/json"}
    if agent_key:
        headers["X-API-Key"] = agent_key
    elif auth:
        if not cfg["partner_key"]:
            raise ArthaError("ARTHA_PARTNER_KEY is not set")
        headers["X-API-Key"] = cfg["partner_key"]
    base = cfg["base_url"] if agent_key else f"{cfg['base_url']}/ai-workforce"
    url = f"{base}/{path.lstrip('/')}"
    if cache.get(OUTAGE_KEY):
        raise ArthaError("Artha is not reachable: paused after repeated failures")
    try:
        res = _http.request(
            method, url, headers=headers, params=params, json=json, timeout=TIMEOUT
        )
    except RequestException as exc:
        _note_failure()
        if isinstance(exc, Timeout):
            # Render's free tier sleeps: the first call after a quiet spell can take about a minute.
            raise ArthaError(f"Artha did not answer within {TIMEOUT} s (it may be waking up). Try again in a minute.") from exc
        raise ArthaError(f"Artha is not reachable ({type(exc).__name__}): check ARTHA_BASE_URL, or try again in a minute.") from exc
    try:
        body = res.json()
    except ValueError:
        body = None
    if res.status_code >= 400:
        message = body.get("message") if isinstance(body, dict) else None
        if isinstance(message, list):
            message = "; ".join(str(m) for m in message)
        logger.warning("[Artha] %s %s -> HTTP %s", method, path, res.status_code)
        raise ArthaError(
            str(message or f"Artha HTTP {res.status_code}"),
            status=res.status_code,
            body=body,
        )
    return body


def _note_failure():
    failures = cache.get(FAILURES_KEY, 0) + 1
    if failures >= OUTAGE_AFTER:
        logger.error("[Artha] unreachable %s times in a minute: pausing calls for %ss", failures, OUTAGE_SECONDS)
        cache.set(OUTAGE_KEY, True, OUTAGE_SECONDS)
        cache.delete(FAILURES_KEY)
    else:
        cache.set(FAILURES_KEY, failures, 60)


def _items(body):
    """List endpoints answer either a list or {items, total}."""
    if isinstance(body, list):
        return body
    if isinstance(body, dict):
        return body.get("items") or []
    return []


# ── account ──


def me():
    return _request("GET", "partner/me")


def public_catalog():
    return _request("GET", "public/catalog", auth=False)


# ── customers ──


def find_customer(external_id):
    for customer in _items(
        _request("GET", "partner/customers", params={"externalId": external_id})
    ):
        if customer.get("externalId") == external_id:
            return customer
    return None


def create_customer(name, external_id):
    return _request(
        "POST",
        "partner/customers",
        json={"name": name[:100], "externalId": external_id},
    )


def get_sales_config(customer_id):
    return _request("GET", f"partner/customers/{customer_id}/sales-config")


def update_sales_config(customer_id, body):
    return _request("PUT", f"partner/customers/{customer_id}/sales-config", json=body)


def whatsapp_status(customer_id):
    return _request("GET", f"partner/customers/{customer_id}/whatsapp")


def whatsapp_connect(customer_id):
    return _request("POST", f"partner/customers/{customer_id}/whatsapp")


def whatsapp_connect_cloud(customer_id, body):
    """The agent's number on the official WhatsApp Cloud API. Body: {accessToken, phoneNumberId, wabaId?};
    Meta checks the token first, and the token is kept only in Artha."""
    return _request("POST", f"partner/customers/{customer_id}/whatsapp/cloud", json=body)


def get_whatsapp_assistant(customer_id):
    return _request("GET", f"partner/customers/{customer_id}/whatsapp-assistant")


def update_whatsapp_assistant(customer_id, body):
    """Saarthi on her own: AI replies on the agent's WhatsApp. Body: {enabled, instructions}."""
    return _request("PUT", f"partner/customers/{customer_id}/whatsapp-assistant", json=body)


def connect_mailbox(customer_id, body):
    """Artha tests the SMTP login before saving it; the password is kept only in Artha."""
    return _request("POST", f"partner/customers/{customer_id}/mailbox", json=body)


def connect_brevo_mailbox(customer_id, body):
    """Sales emails through our Brevo account over HTTPS (Artha's host blocks SMTP). Artha tests the key first."""
    return _request("POST", f"partner/customers/{customer_id}/mailbox/brevo", json=body)


# ── lead autopilot (the hired agents working one pipeline) ──


def get_pipeline(customer_id):
    """One picture of the customer's pipeline: each agent, the funnel, rated leads, today, alerts."""
    return _request("GET", f"partner/customers/{customer_id}/pipeline") or {}


def update_pipeline(customer_id, body):
    """Switch the autopilot on or off and set what it looks for; returns the saved settings."""
    return _request("PUT", f"partner/customers/{customer_id}/pipeline", json=body)


def stop_pipeline_lead(customer_id, lead_id):
    """Stop one lead on every channel (messages, its queued call, its deal)."""
    return _request("POST", f"partner/customers/{customer_id}/pipeline/leads/{lead_id}/stop")


def switch_pipeline_agent(customer_id, agent, on):
    """Switch one agent (sales, whatsapp, email, calling, crm) on or off; the others keep working."""
    return _request(
        "PUT", f"partner/customers/{customer_id}/pipeline/agents/{agent}", json={"on": on}
    )


def search_pipeline_now(customer_id, body):
    """Start the sales agent's lead search now ({query?, location?})."""
    return _request("POST", f"partner/customers/{customer_id}/pipeline/search", json=body)


def agent_call(agent_key, method, path, params=None, json=None):
    """One call to a hired agent's own Artha API; its key reaches only that agent and customer."""
    return _request(method, path, params=params, json=json, agent_key=agent_key)


# ── hires ──


def create_hire(customer_id, agent_id, days, request_id, limits=None, source=None):
    body = {
        "customerId": customer_id,
        "agentId": agent_id,
        "days": int(days),
        "requestId": request_id,
    }
    if limits:
        body["limits"] = limits
    if source:
        # Artha knows purchase / growth_plan / admin only (anything else is a 400); a free trial
        # is an admin grant there, and stays 'trial' in Padosi.
        body["source"] = source if source in ARTHA_SOURCES else "admin"
    return _request("POST", "partner/hires", json=body)


def renew_hire(hire_id, days=None):
    """Extend a hire by `days` (charged for those days); None = by the hire's own length."""
    return _request("POST", f"partner/hires/{hire_id}/renew", json={"days": int(days)} if days else None)


def new_hire_key(hire_id):
    """A new API key for a running hire; the old key stops working. Returns {hireId, apiKey}."""
    return _request("POST", f"partner/hires/{hire_id}/key")


def stop_hire(hire_id):
    return _request("POST", f"partner/hires/{hire_id}/stop")


def list_hires(updated_since=None, limit=100, offset=0):
    params = {"limit": limit, "offset": offset}
    if updated_since:
        params["updatedSince"] = updated_since
    body = _request("GET", "partner/hires", params=params)
    total = body.get("total") if isinstance(body, dict) else None
    return _items(body), total


def hire_usage(hire_id):
    return _request("GET", f"partner/hires/{hire_id}/usage")


def set_hire_limits(hire_id, limits):
    """Our own limits for one hire, e.g. {"dailyLeads": 50}; {} clears them. Artha stops the work at a limit."""
    return _request("PUT", f"partner/hires/{hire_id}/limits", json={"limits": limits or None})


# ── logs and money ──

def activity(limit=50, offset=0, severity=None, q=None):
    """The partner's API activity log (its own keys and every hire key): {items, total}."""
    params = {"limit": limit, "offset": offset}
    if severity:
        params["severity"] = severity
    if q:
        params["q"] = q
    return _request("GET", "partner/activity", params=params) or {}


def ledger(limit=50, offset=0):
    """The partner's wallet history (top-ups, hire charges, refunds): {items, total}."""
    return _request("GET", "partner/ledger", params={"limit": limit, "offset": offset}) or {}
