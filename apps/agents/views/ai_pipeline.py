"""AI Command Center: the agent's hired AI agents working one lead pipeline (Artha lead autopilot).

The page is a shell that loads its data from ai_pipeline_data. The Artha customer always comes
from the logged-in agent's own link, never from the request.
"""

import logging
import re

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.templatetags.static import static
from django.views.decorators.http import require_GET, require_POST

from apps.agents.models import Agent, ArthaCustomerLink
from apps.agents.services import artha_client
from apps.agents.services.artha_client import ArthaError
from apps.agents.services.artha_keys import agent_call

from .ai_agents import _agent_or_error, _body

logger = logging.getLogger(__name__)

CACHE_SECONDS = 60
# Each change calls Artha: a stuck button or a script must not hammer it.
ACTIONS_PER_MINUTE = 20
READS_PER_MINUTE = 90
UUID_RE = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
UNREACHABLE = "Your AI team is not reachable right now. Please try again in a minute."
# (key, lowest, highest): the same ranges Artha accepts.
NUMBER_SETTINGS = (
    ("leadsPerDay", 1, 500),
    ("callAfterHours", 0, 720),
    ("emailAfterDays", 0, 60),
    ("maxFollowUps", 0, 10),
)
FOLLOW_UP_DAYS = (("hot", 1, 30), ("warm", 1, 60))
# Agents with their own on/off switch; Meera's posts are run from her own page.
SWITCHABLE = ("sales", "whatsapp", "email", "calling", "crm")

# Arjun's desk: what the page may read from his own Artha API, and nothing else.
ARJUN = ("sales", "team")
ARJUN_READS = {
    "overview": "sales-agent/overview",
    "status": "sales-agent/discover/status",
    "searches": "sales-agent/searches",
    "prospects": "sales-agent/prospects",
    "outbox": "sales-agent/outbox",
    "conversations": "sales-agent/conversations",
}
OUTBOX_STATUSES = ("pending_review", "approved", "sent", "failed", "rejected")
CONVERSATION_STATUSES = ("open", "needs_human", "closed")
# (field, longest): what a lead added by hand may carry, as Artha accepts it.
LEAD_FIELDS = (("name", 200), ("companyName", 200), ("phone", 30), ("email", 200), ("notes", 1000))
NOT_HIRED = "Add Arjun to your team first."

# The six stations of the page, in the order a lead moves through them.
TEAM = [
    {
        "id": "sales",
        "name": "Arjun",
        "job": "Finds new leads",
        "photo": "images/ai_agents/arjun.webp",
    },
    {
        "id": "whatsapp",
        "name": "Saarthi",
        "job": "Writes on WhatsApp",
        "photo": "images/ai_agents/saarthi.webp",
    },
    {
        "id": "calling",
        "name": "Vaani",
        "job": "Calls the silent ones",
        "photo": "images/ai_agents/vaani.webp",
    },
    {"id": "email", "name": "Email", "job": "Follows up by email", "photo": ""},
    {
        "id": "crm",
        "name": "Smriti",
        "job": "Rates and tracks every lead",
        "photo": "images/ai_agents/smriti.webp",
    },
    {
        "id": "social",
        "name": "Meera",
        "job": "Keeps your pages active",
        "photo": "images/ai_agents/meera.webp",
    },
]


def _cache_key(agent):
    return f"artha:pipeline:{agent.pk}"


def _customer_id(agent):
    return (
        ArthaCustomerLink.objects.filter(agent=agent)
        .values_list("artha_customer_id", flat=True)
        .first()
    )


def _number(value, low, high):
    """A whole number inside [low, high], or None when the value is not a number."""
    if isinstance(value, bool):
        return None
    try:
        return min(max(int(value), low), high)
    except (TypeError, ValueError):
        return None


def clean_settings(data):
    """Only the settings an agent may change, in the types Artha expects; the rest is dropped."""
    body = {}
    if isinstance(data.get("enabled"), bool):
        body["enabled"] = data["enabled"]
    for key in ("queries", "locations"):
        if isinstance(data.get(key), list):
            values = [str(v).strip()[:100] for v in data[key] if isinstance(v, str)]
            body[key] = list(dict.fromkeys(v for v in values if v))[:20]
    for key, low, high in NUMBER_SETTINGS:
        number = _number(data.get(key), low, high)
        if number is not None:
            body[key] = number
    days = data.get("followUpDays")
    if isinstance(days, dict):
        cleaned = {
            k: _number(days.get(k), low, high) for k, low, high in FOLLOW_UP_DAYS
        }
        cleaned = {k: v for k, v in cleaned.items() if v is not None}
        if cleaned:
            body["followUpDays"] = cleaned
    return body


def _too_many(agent, kind="actions", limit=ACTIONS_PER_MINUTE):
    key = f"artha:pipeline-{kind}:{agent.pk}"
    used = cache.get(key, 0)
    if used >= limit:
        return JsonResponse(
            {"success": False, "message": "Too many changes at once. Please wait a minute."}, status=429
        )
    cache.set(key, used + 1, 60)
    return None


def _action_customer(request):
    """(agent, Artha customer id, None) for a change the logged-in agent may make, or (.., .., error)."""
    agent, error = _agent_or_error(request)
    if error:
        return None, None, error
    limited = _too_many(agent)
    if limited:
        return agent, None, limited
    customer_id = _customer_id(agent)
    if not customer_id:
        return agent, None, JsonResponse(
            {"success": False, "message": "Hire your AI team first."}, status=400
        )
    return agent, customer_id, None


def _artha_failure(exc, action):
    """Artha's 4xx messages are written for people, so the agent sees the real reason. An outage,
    a timeout or our own partner key being refused (401) gets the generic line and an error log."""
    status = exc.status
    if status and 400 <= status < 500 and status != 401:
        logger.warning("[Artha] pipeline %s refused: %s (HTTP %s)", action, exc, status)
        return JsonResponse(
            {"success": False, "message": str(exc)}, status=429 if status == 429 else 400
        )
    logger.error("[Artha] pipeline %s failed: %s (HTTP %s)", action, exc, status)
    return JsonResponse({"success": False, "message": UNREACHABLE}, status=502)


@login_required(login_url="agents:agent_login")
@require_GET
def ai_command_center(request):
    if not Agent.objects.filter(user=request.user).exists():
        return redirect("agents:agent_dashboard")
    team = [{**t, "photo": static(t["photo"]) if t["photo"] else ""} for t in TEAM]
    return render(request, "agents/ai_command_center.html", {"team": team})


@require_GET
def ai_pipeline_data(request):
    agent, error = _agent_or_error(request)
    if error:
        return error
    customer_id = _customer_id(agent)
    if not customer_id or not artha_client.is_configured():
        return JsonResponse({"success": True, "linked": False})
    pipeline = cache.get(_cache_key(agent))
    if pipeline is None:
        try:
            pipeline = artha_client.get_pipeline(customer_id)
        except ArthaError as exc:
            return _artha_failure(exc, "read")
        cache.set(_cache_key(agent), pipeline, CACHE_SECONDS)
    return JsonResponse({"success": True, "linked": True, "pipeline": pipeline})


@require_POST
def ai_pipeline_settings(request):
    agent, customer_id, error = _action_customer(request)
    if error:
        return error
    body = clean_settings(_body(request))
    if not body:
        return JsonResponse(
            {"success": False, "message": "Nothing to save."}, status=400
        )
    try:
        settings = artha_client.update_pipeline(customer_id, body)
    except ArthaError as exc:
        return _artha_failure(exc, "settings")
    cache.delete(_cache_key(agent))
    return JsonResponse({"success": True, "settings": settings})


@require_POST
def ai_pipeline_stop(request):
    agent, customer_id, error = _action_customer(request)
    if error:
        return error
    lead_id = str(_body(request).get("lead") or "").lower()
    if not UUID_RE.match(lead_id):
        return JsonResponse(
            {"success": False, "message": "Lead not found."}, status=404
        )
    try:
        artha_client.stop_pipeline_lead(customer_id, lead_id)
    except ArthaError as exc:
        if exc.status == 404:
            return JsonResponse(
                {"success": False, "message": "Lead not found."}, status=404
            )
        return _artha_failure(exc, "stop")
    cache.delete(_cache_key(agent))
    return JsonResponse({"success": True})


@require_POST
def ai_pipeline_agent(request):
    """Switches one AI agent on or off; the rest of the team keeps working."""
    agent, customer_id, error = _action_customer(request)
    if error:
        return error
    data = _body(request)
    name, on = data.get("agent"), data.get("on")
    if name not in SWITCHABLE or not isinstance(on, bool):
        return JsonResponse(
            {"success": False, "message": "Unknown agent."}, status=400
        )
    try:
        artha_client.switch_pipeline_agent(customer_id, name, on)
    except ArthaError as exc:
        return _artha_failure(exc, "switch")
    cache.delete(_cache_key(agent))
    return JsonResponse({"success": True})


@require_POST
def ai_pipeline_search(request):
    """Arjun's lead search right now; an empty query uses the autopilot's first one."""
    agent, customer_id, error = _action_customer(request)
    if error:
        return error
    data = _body(request)
    body = {
        k: str(data[k]).strip()[:100]
        for k in ("query", "location")
        if isinstance(data.get(k), str) and data[k].strip()
    }
    try:
        artha_client.search_pipeline_now(customer_id, body)
    except ArthaError as exc:
        return _artha_failure(exc, "search")
    cache.delete(_cache_key(agent))
    return JsonResponse({"success": True})


def _texts(data, fields):
    """The non-empty text fields of data, trimmed and cut to their longest allowed length."""
    return {
        key: data[key].strip()[:longest]
        for key, longest in fields
        if isinstance(data.get(key), str) and data[key].strip()
    }


def _arjun(agent, method, path, params=None, json=None):
    try:
        data = agent_call(agent, ARJUN, method, path, params=params, json=json)
    except LookupError:
        return JsonResponse({"success": False, "message": NOT_HIRED}, status=400)
    except ArthaError as exc:
        if exc.status == 404:
            return JsonResponse({"success": False, "message": "Not found."}, status=404)
        return _artha_failure(exc, f"arjun {method} {path.split('/')[1]}")
    return JsonResponse({"success": True, "data": data})


@require_GET
def arjun_data(request, part):
    """One part of Arjun's desk, read live with his own key."""
    agent, error = _agent_or_error(request)
    if error:
        return error
    if part not in ARJUN_READS:
        return JsonResponse({"success": False, "message": "Not found."}, status=404)
    limited = _too_many(agent, "reads", READS_PER_MINUTE)
    if limited:
        return limited
    status = request.GET.get("status")
    params = {"status": status} if part == "outbox" and status in OUTBOX_STATUSES else None
    return _arjun(agent, "GET", ARJUN_READS[part], params=params)


@require_POST
def arjun_action(request, action):
    """A change on Arjun's desk. Only these actions exist, each with a cleaned body."""
    agent, _customer_id, error = _action_customer(request)
    if error:
        return error
    data = _body(request)
    item = str(data.get("id") or "").lower()
    if action == "stop":
        return _arjun(agent, "POST", "sales-agent/discover/stop")
    if action == "approve_all":
        return _arjun(agent, "POST", "sales-agent/outbox/approve-all")
    if action == "add":
        lead = _texts(data, LEAD_FIELDS)
        if not (lead.get("phone") or lead.get("email")):
            return JsonResponse(
                {"success": False, "message": "Give a phone number or an email."}, status=400
            )
        return _arjun(agent, "POST", "sales-agent/prospects", json={"prospects": [lead]})
    if not UUID_RE.match(item):
        return JsonResponse({"success": False, "message": "Not found."}, status=404)
    if action in ("approve", "reject"):
        return _arjun(agent, "POST", f"sales-agent/outbox/{item}/{action}")
    if action == "edit":
        body = _texts(data, (("body", 4000), ("subject", 200)))
        if not body.get("body"):
            return JsonResponse({"success": False, "message": "The message is empty."}, status=400)
        return _arjun(agent, "PUT", f"sales-agent/outbox/{item}", json=body)
    if action == "conversation" and data.get("status") in CONVERSATION_STATUSES:
        return _arjun(
            agent, "PUT", f"sales-agent/conversations/{item}/status", json={"status": data["status"]}
        )
    if action == "remove":
        return _arjun(agent, "DELETE", f"sales-agent/prospects/{item}")
    return JsonResponse({"success": False, "message": "Unknown action."}, status=400)
