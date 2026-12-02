"""Artha (AI workforce) partner API client.

PadosiAgent is an Artha partner: it creates one Artha customer per insurance agent and hires
AI agents for them, paid from Padosi's Artha wallet. Every call uses the partner key, so the
per-hire customer keys Artha returns are never stored here.

Config from the environment only (the key is a wallet credential, never put it in SiteSetting):
  ARTHA_BASE_URL     default http://localhost:2785
  ARTHA_PARTNER_KEY  the partner API key
"""

import logging
import os

import requests
from requests.exceptions import RequestException

logger = logging.getLogger(__name__)

TIMEOUT = 15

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


def get_config():
    base = (
        (os.environ.get("ARTHA_BASE_URL") or "http://localhost:2785")
        .strip()
        .rstrip("/")
    )
    if not base.endswith("/api"):
        base = f"{base}/api"
    return {
        "base_url": base,
        "partner_key": (os.environ.get("ARTHA_PARTNER_KEY") or "").strip(),
    }


def is_configured():
    return bool(get_config()["partner_key"])


def _request(method, path, params=None, json=None, auth=True):
    cfg = get_config()
    headers = {"Accept": "application/json"}
    if auth:
        if not cfg["partner_key"]:
            raise ArthaError("ARTHA_PARTNER_KEY is not set")
        headers["X-API-Key"] = cfg["partner_key"]
    url = f"{cfg['base_url']}/ai-workforce/{path.lstrip('/')}"
    try:
        res = requests.request(
            method, url, headers=headers, params=params, json=json, timeout=TIMEOUT
        )
    except RequestException as exc:
        raise ArthaError(f"Artha is not reachable: {type(exc).__name__}") from exc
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
