"""AI agents for the mobile app: what the website's AI Agents tab and AI Command Center do.

Every route runs the website's own view for the agent of the login token, so the checks (which
AI agents are hired, cleaned input, rate limits) and the messages are one piece of code for both.
The agent always comes from the token, never from the request body or path.
"""

import json
import re
from contextlib import contextmanager

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status

from fastapi_app.config import get_base_url
from fastapi_app.dependencies.auth import get_current_agent
from fastapi_app.models.agent import Agent
from fastapi_app.utils.client_ip import get_client_ip

router = APIRouter(prefix="/v1/agents/ai", tags=["AI Agents"])

# The largest body a desk needs is a pasted contact list; the website's own limit is 2.5 MB.
MAX_BODY_BYTES = 256 * 1024
Slug = Path(pattern=r"^[A-Za-z0-9_-]+$", max_length=40)


async def json_body(request: Request) -> dict:
    """The request's JSON object; anything else counts as empty, like on the website."""
    too_large = HTTPException(
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Request is too large."
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise too_large
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise too_large
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


@contextmanager
def _django_thread():
    """These routes run outside Django's request cycle, which is what normally drops dead DB connections."""
    from django.db import close_old_connections

    close_old_connections()
    try:
        yield
    finally:
        close_old_connections()


def _django_agent(agent: Agent):
    from apps.agents.models import Agent as DjangoAgent

    found = DjangoAgent.objects.filter(pk=agent.id).first()
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Agent profile not found.")
    return found


def _run(view, request: Request, agent: Agent, body: dict | None = None, **kwargs) -> Response:
    """Runs a website view as this agent and returns its JSON and status unchanged."""
    from django.http import HttpRequest, QueryDict

    with _django_thread():
        host = request.headers.get("host", "")
        django_request = HttpRequest()
        django_request.method = "GET" if body is None else "POST"
        django_request.GET = QueryDict(request.url.query)
        django_request._body = b"" if body is None else json.dumps(body).encode()
        django_request.META = {
            "HTTP_HOST": host,
            "SERVER_NAME": host.split(":")[0] or "localhost",
            "SERVER_PORT": "443",
            "REMOTE_ADDR": get_client_ip(request),
            "HTTP_X_FORWARDED_PROTO": request.headers.get("x-forwarded-proto")
            or request.url.scheme,
        }
        # Read by apps.agents.views.ai_agents._agent_or_error in place of a browser session.
        django_request.api_agent = _django_agent(agent)
        result = view(django_request, **kwargs)
        return Response(
            content=result.content,
            status_code=result.status_code,
            media_type="application/json",
        )


def _photo(request: Request, path: str) -> str:
    from django.templatetags.static import static

    if not path:
        return ""
    return get_base_url(request, path if path.startswith("/") else static(path))


def _hire(hire):
    if hire is None:
        return None
    return {
        "agent": hire.artha_agent_id,
        "status": hire.status,
        "days": hire.days,
        "starts_at": hire.starts_at.isoformat() if hire.starts_at else None,
        "ends_at": hire.ends_at.isoformat() if hire.ends_at else None,
    }


@router.get(
    "/catalog", summary="AI agents to hire, their prices and this agent's own hires"
)
def catalog(request: Request, agent: Agent = Depends(get_current_agent)):
    """`self_hire` true: buy with `/buy` then `/verify`. False: send `/request` to the sales team."""
    from apps.agents.views.dashboard_common import AI_DESKS, ai_agents_context

    with _django_thread():
        ctx = ai_agents_context(_django_agent(agent))
        return {
            "success": True,
            "self_hire": ctx["ai_self_hire"],
            "has_hires": ctx["ai_has_hires"],
            "team_prices": ctx["ai_team_prices"],
            "team_hire": _hire(ctx["ai_team_hire"]),
            "my_agents": [_hire(h) for h in ctx["my_ai_agents"]],
            "agents": [
                {
                    "key": row["key"],
                    "agent": row.get("artha_id"),
                    "name": row["name"],
                    "role": row["role"],
                    "description": row["desc"],
                    "tags": row["tags"],
                    "color": row["color"],
                    "photo": _photo(request, row["photo"]),
                    "prices": row["prices"],
                    "hire": _hire(row["hire"]),
                    "has_desk": row.get("artha_id") in AI_DESKS,
                }
                for row in ctx["ai_agents_catalog"]
            ],
        }


@router.get(
    "/team", summary="The AI agents shown in the Command Center, in pipeline order"
)
def team(request: Request, agent: Agent = Depends(get_current_agent)):
    """Only the hired agents; with none hired yet, the whole team with `hired` false (an offer)."""
    from apps.agents.views.ai_pipeline import team_for

    with _django_thread():
        members = team_for(_django_agent(agent))
        return {
            "success": True,
            "team": [{**m, "photo": _photo(request, m["photo"])} for m in members],
        }


@router.get(
    "/status",
    summary="Usage against limits and the WhatsApp connection of this agent's AI agents",
)
def hire_status(request: Request, agent: Agent = Depends(get_current_agent)):
    from apps.agents.views.ai_agents import ai_agent_status

    return _run(ai_agent_status, request, agent)


@router.post(
    "/request", summary="Ask the sales team for an AI agent (when self-hire is off)"
)
def request_agent(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body: `agent` (its name), `name`, `mobile` (10 digits), optional `time` and `note`."""
    from apps.agents.views.ai_agents import ai_agent_request

    return _run(ai_agent_request, request, agent, body)


@router.post(
    "/buy", summary="Start a Razorpay order for an AI agent (when self-hire is on)"
)
def buy(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body: `agent`, `days` (one of the catalog's price options). The price is always the server's."""
    from apps.agents.views.ai_agents import ai_agent_buy

    return _run(ai_agent_buy, request, agent, body)


@router.post("/verify", summary="Finish a paid order and switch the AI agent on")
def verify(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body: `razorpay_order_id`, `razorpay_payment_id`. Only the agent who opened the order can finish it."""
    from apps.agents.views.ai_agents import ai_agent_verify

    return _run(ai_agent_verify, request, agent, body)


@router.get(
    "/pipeline", summary="Command Center data: agents, alerts, leads, funnel, settings"
)
def pipeline(request: Request, agent: Agent = Depends(get_current_agent)):
    """`linked` false means no AI agent is hired yet. Kept for 60 seconds per agent."""
    from apps.agents.views.ai_pipeline import ai_pipeline_data

    return _run(ai_pipeline_data, request, agent)


@router.post("/pipeline/settings", summary="Autopilot on/off and its plan")
def pipeline_settings(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body, all optional: `enabled`, `queries`, `locations`, `leadsPerDay`, `callAfterHours`,
    `emailAfterDays`, `maxFollowUps`, `followUpDays` {hot, warm}."""
    from apps.agents.views.ai_pipeline import ai_pipeline_settings

    return _run(ai_pipeline_settings, request, agent, body)


@router.post("/pipeline/stop", summary="Stop contacting one lead")
def pipeline_stop(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body: `lead` (the lead's id from `/pipeline`)."""
    from apps.agents.views.ai_pipeline import ai_pipeline_stop

    return _run(ai_pipeline_stop, request, agent, body)


@router.post("/pipeline/agent", summary="Switch one AI agent on or off")
def pipeline_agent(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body: `agent` (sales, whatsapp, email, calling or crm), `on` (true or false)."""
    from apps.agents.views.ai_pipeline import ai_pipeline_agent

    return _run(ai_pipeline_agent, request, agent, body)


@router.post("/pipeline/search", summary="Run Arjun's lead search now")
def pipeline_search(
    request: Request,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Body, all optional: `query`, `location`, `source`, `radiusKm`, `areas`, `grid`, `expand`, `cellKm`."""
    from apps.agents.views.ai_pipeline import ai_pipeline_search

    return _run(ai_pipeline_search, request, agent, body)


@router.get("/desks", summary="The desks this agent can open, with each desk's parts and actions")
def desks(agent: Agent = Depends(get_current_agent)):
    """What `/desk/{name}/{part}` and `/desk/{name}/do/{action}` accept, straight from the server's own list.

    `needs` are ids to send (`id`, `thread`): in the query for a part, in the body for an action.
    """
    from apps.agents.views.ai_desks import DESKS
    from apps.agents.views.ai_pipeline import hired_stations

    with _django_thread():
        hired = hired_stations(_django_agent(agent))

    def needs(path):
        return re.findall(r"\{(\w+)\}", path)

    return {
        "success": True,
        "desks": {
            key: {
                "name": desk["name"],
                "parts": {
                    part: {"needs": needs(path), "filters": sorted(desk.get("params", {}).get(part, {}))}
                    for part, path in desk["reads"].items()
                },
                "actions": {
                    action: {
                        "needs": needs(spec["path"]),
                        "fields": sorted(spec.get("fields", {})),
                        "required": list(spec.get("required", ())),
                        "one_of": list(spec.get("one_of", ())),
                    }
                    for action, spec in desk["actions"].items()
                },
            }
            for key, desk in DESKS.items()
            if key in hired
        },
    }


@router.get("/desk/{name}/{part}", summary="Read one part of an AI agent's desk")
def desk_read(
    request: Request,
    name: str = Slug,
    part: str = Slug,
    agent: Agent = Depends(get_current_agent),
):
    """`name` is the agent (sales, whatsapp, calling, crm, social); filters go in the query string."""
    from apps.agents.views.ai_desks import desk_data

    return _run(desk_data, request, agent, name=name, part=part)


@router.post("/desk/{name}/do/{action}", summary="Do one action on an AI agent's desk")
def desk_do(
    request: Request,
    name: str = Slug,
    action: str = Slug,
    body: dict = Depends(json_body),
    agent: Agent = Depends(get_current_agent),
):
    """Only the actions that desk lists are accepted, each with a cleaned body."""
    from apps.agents.views.ai_desks import desk_action

    return _run(desk_action, request, agent, body, name=name, action=action)
