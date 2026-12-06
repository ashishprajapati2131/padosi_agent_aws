"""Insurance agent endpoints for Artha AI agents (dashboard "AI Agents" tab).

Flag ai_agents_self_hire ON: buy -> Razorpay -> verify (the webhook and recover_orphaned_payments
fulfil the same AiAgentOrder if the tab closes). OFF: request creates a sales ticket.
"""

import logging
import time
from json import JSONDecodeError, loads as json_loads

from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST

from apps.agents.models import Agent, AiAgentOrder
from apps.agents.services import ai_agents
from apps.agents.services.artha_client import AGENT_MAP, PADOSI_NAME_BY_ARTHA_ID

logger = logging.getLogger(__name__)

REQUESTS_PER_HOUR = 5


def _body(request):
    try:
        return json_loads(request.body or b"{}")
    except (JSONDecodeError, ValueError):
        return request.POST


def _agent_or_error(request):
    # The mobile API (fastapi_app/routers/ai_agents.py) puts the agent of its login token here.
    # A browser cannot: this is an attribute our own code sets, not something read from the request.
    api_agent = getattr(request, "api_agent", None)
    if api_agent is not None:
        return api_agent, None
    if not request.user.is_authenticated:
        return None, JsonResponse(
            {"success": False, "message": "Please log in again."}, status=401
        )
    agent = Agent.objects.filter(user=request.user).first()
    if not agent:
        return None, JsonResponse(
            {"success": False, "message": "Agent not found."}, status=403
        )
    return agent, None


def _artha_id(value):
    """Accept a Padosi name (arjun) or an Artha id (sales); None when unknown."""
    value = str(value or "").strip().lower()
    if value in AGENT_MAP:
        return AGENT_MAP[value]
    return value if value in PADOSI_NAME_BY_ARTHA_ID else None


@require_POST
def ai_agent_buy(request):
    agent, error = _agent_or_error(request)
    if error:
        return error
    if not ai_agents.self_hire_enabled():
        return JsonResponse(
            {
                "success": False,
                "message": "Online hiring is off. Please send a request instead.",
            },
            status=403,
        )
    data = _body(request)
    artha_id = _artha_id(data.get("agent"))
    try:
        days = int(data.get("days") or 0)
    except (TypeError, ValueError):
        days = 0
    # Price comes from the server catalog for this exact plan, never from the client.
    option = (
        next((o for o in ai_agents.price_options(artha_id) if o["days"] == days), None)
        if artha_id
        else None
    )
    if not option:
        return JsonResponse(
            {"success": False, "message": "This plan is not available."}, status=400
        )

    from apps.agents.services.razorpay_checkout import (
        checkout_payload,
        create_checkout_order,
        gateway_failure_message,
    )

    amount_paise = int(round(option["total"] * 100))
    order_id, is_mock = create_checkout_order(
        amount_paise,
        f"aiag_{agent.pk}_{int(time.time())}",
        request,
        notes={"agent_id": agent.pk, "artha_agent_id": artha_id, "days": days},
    )
    if not order_id or is_mock:
        return JsonResponse({"success": False, "message": gateway_failure_message()})
    AiAgentOrder.objects.create(
        razorpay_order_id=order_id,
        agent=agent,
        artha_agent_id=artha_id,
        plan_label=option["label"],
        days=days,
        amount_paise=amount_paise,
    )
    return JsonResponse(
        checkout_payload(
            order_id, amount_paise, agent, extra={"total_amount": option["total"]}
        )
    )


@require_POST
def ai_agent_verify(request):
    agent, error = _agent_or_error(request)
    if error:
        return error
    data = _body(request)
    order_id = str(data.get("razorpay_order_id") or "")
    payment_id = str(data.get("razorpay_payment_id") or "")
    # Only the agent who opened the checkout can complete it from the browser.
    if not AiAgentOrder.objects.filter(
        razorpay_order_id=order_id, agent=agent
    ).exists():
        return JsonResponse(
            {"success": False, "message": "Order not found."}, status=404
        )
    try:
        order, _fulfilled = ai_agents.fulfil_ai_agent_order(order_id, payment_id)
    except ai_agents.AiAgentPaymentRejected as exc:
        return JsonResponse({"success": False, "message": str(exc)}, status=400)
    except Exception:
        logger.exception("AI agent order %s fulfilment failed", order_id)
        return JsonResponse(
            {
                "success": False,
                "message": "Payment received. We are activating your agent.",
            },
            status=500,
        )
    return JsonResponse({"success": True, "status": order.status})


@require_POST
def ai_agent_request(request):
    """'Request an AI agent' form -> ticket in Admin → Contact Inbox for the sales team."""
    agent, error = _agent_or_error(request)
    if error:
        return error
    data = _body(request)
    label = str(data.get("agent") or "").strip()[:60]
    name = str(data.get("name") or "").strip()[:100]
    mobile = "".join(ch for ch in str(data.get("mobile") or "") if ch.isdigit())[-10:]
    if not label or not name:
        return JsonResponse(
            {
                "success": False,
                "message": "Please choose an agent and enter your name.",
            },
            status=400,
        )
    if len(mobile) != 10 or mobile[0] not in "6789":
        return JsonResponse(
            {
                "success": False,
                "message": "Please enter a valid 10-digit mobile number.",
            },
            status=400,
        )
    key = f"ai-agent-request:{agent.pk}"
    if cache.get(key, 0) >= REQUESTS_PER_HOUR:
        return JsonResponse(
            {
                "success": False,
                "message": "We already have your request. Our team will call you soon.",
            },
            status=429,
        )
    cache.set(key, cache.get(key, 0) + 1, 60 * 60)

    from apps.admin_panel.models import ContactSubmission

    lines = [
        f"AI agent requested: {label}",
        f"Best time to call: {str(data.get('time') or 'Any time')[:40]}",
        f"Padosi agent #{agent.pk}",
    ]
    note = str(data.get("note") or "").strip()[:500]
    if note:
        lines.append(f"Note: {note}")
    ticket = ContactSubmission.objects.create(
        name=name,
        email=agent.email or "",
        mobile=mobile,
        company="Insurance agent",
        subject=f"AI Agent: {label}"[:100],
        message="\n".join(lines),
        agent_id=agent.pk,
    )
    return JsonResponse({"success": True, "reference_id": ticket.reference_id})


@require_GET
def ai_agent_status(request):
    """Usage vs limits and WhatsApp status for the agent's own AI agents (filled in by the tab)."""
    agent, error = _agent_or_error(request)
    if error:
        return error
    return JsonResponse({"success": True, **ai_agents.live_status(agent)})
