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
from apps.agents.services.artha_client import ARTHA_AGENT_IDS, ArthaError
from apps.agents.services.artha_keys import running_hires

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
# Artha's map sources for Arjun's search; "all" tries each one that has a key on Artha, in turn.
SEARCH_SOURCES = (
    "all",
    "osm",
    "tomtom",
    "here",
    "google",
    "foursquare",
    "serpapi",
    "apify",
    "web",
    "outscraper",
)
# Agents with their own on/off switch; Meera's posts are run from her own page.
SWITCHABLE = ("sales", "whatsapp", "email", "calling", "crm")
# The running Artha hires that unlock each station; email is a channel of the sales agent.
HIRES = {
    "sales": ("sales", "team"),
    "email": ("sales", "team"),
    "whatsapp": ("whatsapp", "team"),
    "calling": ("calling", "team"),
    "crm": ("crm", "team"),
    "social": ("social", "team"),
}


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


def hired_stations(agent):
    """Stations the agent hired and may see and run; nothing else is shown or accepted."""
    running = set(
        running_hires(agent, ARTHA_AGENT_IDS).values_list("artha_agent_id", flat=True)
    )
    return {station for station, ids in HIRES.items() if running.intersection(ids)}


def team_for(agent):
    """The stations to show: the hired ones; with none hired yet, the whole team as an offer."""
    hired = hired_stations(agent)
    return [
        {**t, "photo": static(t["photo"]) if t["photo"] else "", "hired": t["id"] in hired}
        for t in TEAM
        if t["id"] in hired or not hired
    ]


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


def clean_search(data):
    """Arjun's search options in the types Artha expects; anything else is dropped."""
    body = {
        k: data[k].strip()[:100]
        for k in ("query", "location")
        if isinstance(data.get(k), str) and data[k].strip()
    }
    if data.get("source") in SEARCH_SOURCES:
        body["source"] = data["source"]
    for key, high in (("radiusKm", 100), ("cellKm", 50)):
        number = _number(data.get(key), 1, high)
        if number is not None:
            body[key] = number
    for key in ("grid", "expand"):
        if isinstance(data.get(key), bool):
            body[key] = data[key]
    areas = data.get("areas")
    if isinstance(areas, str):
        areas = re.split(r"[,\n]", areas)
    if isinstance(areas, list):
        cleaned = [a.strip()[:100] for a in areas if isinstance(a, str) and a.strip()]
        if cleaned:
            body["areas"] = list(dict.fromkeys(cleaned))[:100]
    return body


def _too_many(agent, kind="actions", limit=ACTIONS_PER_MINUTE):
    key = f"artha:pipeline-{kind}:{agent.pk}"
    used = cache.get(key, 0)
    if used >= limit:
        return JsonResponse(
            {
                "success": False,
                "message": "Too many changes at once. Please wait a minute.",
            },
            status=429,
        )
    cache.set(key, used + 1, 60)
    return None


def _action_customer(request, station=None):
    """(agent, Artha customer id, None) for a change the logged-in agent may make, or (.., .., error).

    With a station, the agent must have hired it: a page or script cannot run an agent not paid for.
    """
    agent, error = _agent_or_error(request)
    if error:
        return None, None, error
    if station and station not in hired_stations(agent):
        name = next((t["name"] for t in TEAM if t["id"] == station), "This agent")
        return (
            agent,
            None,
            JsonResponse(
                {"success": False, "message": f"Add {name} to your team first."},
                status=403,
            ),
        )
    limited = _too_many(agent)
    if limited:
        return agent, None, limited
    customer_id = _customer_id(agent)
    if not customer_id:
        return (
            agent,
            None,
            JsonResponse(
                {"success": False, "message": "Hire your AI team first."}, status=400
            ),
        )
    return agent, customer_id, None


def _artha_failure(exc, action):
    """Artha's 4xx messages are written for people, so the agent sees the real reason. An outage,
    a timeout or our own partner key being refused (401) gets the generic line and an error log."""
    status = exc.status
    if status and 400 <= status < 500 and status != 401:
        logger.warning("[Artha] pipeline %s refused: %s (HTTP %s)", action, exc, status)
        return JsonResponse(
            {"success": False, "message": str(exc)},
            status=429 if status == 429 else 400,
        )
    logger.error("[Artha] pipeline %s failed: %s (HTTP %s)", action, exc, status)
    return JsonResponse({"success": False, "message": UNREACHABLE}, status=502)


@login_required(login_url="agents:agent_login")
@require_GET
def ai_command_center(request):
    if not Agent.objects.filter(user=request.user).exists():
        return redirect("agents:agent_dashboard")
    agent = Agent.objects.filter(user=request.user).first()
    return render(request, "agents/ai_command_center.html", {"team": team_for(agent)})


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
    hired = hired_stations(agent)
    if not hired:
        return JsonResponse({"success": True, "linked": False})
    pipeline = {
        **pipeline,
        "agents": [a for a in pipeline.get("agents") or [] if a.get("id") in hired],
    }
    return JsonResponse({"success": True, "linked": True, "pipeline": pipeline})


@require_POST
def ai_pipeline_settings(request):
    agent, customer_id, error = _action_customer(request, "sales")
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
    agent, customer_id, error = _action_customer(request, "sales")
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
    data = _body(request)
    name, on = data.get("agent"), data.get("on")
    if name not in SWITCHABLE or not isinstance(on, bool):
        return JsonResponse({"success": False, "message": "Unknown agent."}, status=400)
    agent, customer_id, error = _action_customer(request, name)
    if error:
        return error
    try:
        artha_client.switch_pipeline_agent(customer_id, name, on)
    except ArthaError as exc:
        return _artha_failure(exc, "switch")
    cache.delete(_cache_key(agent))
    return JsonResponse({"success": True})


@require_POST
def ai_pipeline_search(request):
    """Arjun's lead search right now; an empty query uses the autopilot's first one."""
    agent, customer_id, error = _action_customer(request, "sales")
    if error:
        return error
    try:
        artha_client.search_pipeline_now(customer_id, clean_search(_body(request)))
    except ArthaError as exc:
        return _artha_failure(exc, "search")
    cache.delete(_cache_key(agent))
    return JsonResponse({"success": True})
