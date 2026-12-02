"""Admin → AI Agents: the sales team's console for Artha AI agents (managed service).

Connection card (Artha partner/me), every hire with filters and retry / renew / stop, and per
hire: usage vs plan limits, Arjun (sales agent) setup and the customer's WhatsApp connection.
Assigning an agent from the agent page works whatever the ai_agents_self_hire flag says.
"""

import logging
import uuid

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.admin_panel.auth import _get_admin_from_session
from apps.admin_panel.models import AdminActivityLog
from apps.agents.models import Agent, ArthaAgentHire, ArthaCustomerLink
from apps.agents.services import ai_agents, artha_client
from apps.agents.services.artha_client import ArthaError

logger = logging.getLogger(__name__)

AGENT_CHOICES = [
    (artha_id, f"{name.title()} ({artha_id})")
    for name, artha_id in artha_client.AGENT_MAP.items()
]
MAX_ASSIGN_DAYS = 3650


def _lines(value, limit=20):
    return [
        line.strip()[:200] for line in str(value or "").splitlines() if line.strip()
    ][:limit]


def ai_agents_index(request):
    status = request.GET.get("status", "").strip()
    agent_id = request.GET.get("agent", "").strip()
    source = request.GET.get("source", "").strip()
    search = request.GET.get("q", "").strip()

    qs = ArthaAgentHire.objects.select_related("agent")
    if status in dict(ArthaAgentHire.STATUS_CHOICES):
        qs = qs.filter(status=status)
    if agent_id in artha_client.ARTHA_AGENT_IDS:
        qs = qs.filter(artha_agent_id=agent_id)
    if source in dict(ArthaAgentHire.SOURCE_CHOICES):
        qs = qs.filter(source=source)
    if search:
        cond = (
            Q(agent__fullname__icontains=search)
            | Q(agent__email__icontains=search)
            | Q(agent__mobile__icontains=search)
            | Q(request_id__icontains=search)
        )
        if search.isdigit():
            cond |= Q(agent_id=int(search))
        qs = qs.filter(cond)
    page = Paginator(qs.order_by("-created_at"), 25).get_page(
        request.GET.get("page", 1)
    )

    connection = {"configured": artha_client.is_configured()}
    if connection["configured"]:
        try:
            connection["me"] = artha_client.me()
        except ArthaError as exc:
            connection["error"] = str(exc)

    return render(
        request,
        "admin/ai_agents/index.html",
        {
            "page_obj": page,
            "connection": connection,
            "base_url": artha_client.get_config()["base_url"],
            "self_hire_on": ai_agents.self_hire_enabled(),
            "status_choices": ArthaAgentHire.STATUS_CHOICES,
            "source_choices": ArthaAgentHire.SOURCE_CHOICES,
            "agent_choices": AGENT_CHOICES,
            "filters": {
                "status": status,
                "agent": agent_id,
                "source": source,
                "q": search,
            },
            "pending_count": ArthaAgentHire.objects.filter(status="pending").count(),
            "failed_count": ArthaAgentHire.objects.filter(status="failed").count(),
        },
    )


def _sales_defaults(agent):
    """Arjun's persona/product/ICP pre-filled from the insurance agent's own profile."""
    from apps.agents.services.agent_city import agent_city_label

    try:
        city = agent_city_label(agent) or ""
    except Exception:
        city = ""
    try:
        website = settings.APP_URL.rstrip("/") + reverse(
            "agents:agent_public_profile", args=[agent.agent_slug()]
        )
    except Exception:
        website = ""
    return {
        "enabled": False,
        "persona": {
            "name": agent.fullname or "",
            "company": agent.fullname or "",
            "role": "Insurance Advisor",
            "tone": "friendly, direct",
            "website": website,
        },
        "product": {
            "name": "Insurance advice",
            "description": "Life, health and motor insurance plans, compared and explained.",
            "goal": "Book a call",
            "bookingUrl": website,
            "pricing": "",
            "benefits": [],
        },
        "icp": {"industries": [], "titles": [], "geography": [city] if city else []},
        "schedule": {
            "quietStart": "21:00",
            "quietEnd": "09:00",
            "timezone": "Asia/Kolkata",
        },
        "whatsapp": {"sessionId": ""},
    }


def ai_agents_detail(request, hire_id):
    hire = get_object_or_404(
        ArthaAgentHire.objects.select_related("agent", "order"), pk=hire_id
    )
    link = ArthaCustomerLink.objects.filter(agent_id=hire.agent_id).first()
    ctx = {
        "hire": hire,
        "link": link,
        "agent": hire.agent,
        "is_sales": hire.artha_agent_id in ("sales", "team"),
    }
    if hire.artha_hire_id:
        try:
            ctx["usage"] = artha_client.hire_usage(hire.artha_hire_id)
        except ArthaError as exc:
            ctx["usage_error"] = str(exc)
    if link:
        try:
            wa = artha_client.whatsapp_status(link.artha_customer_id) or {}
            qr = str(wa.get("qr") or wa.get("qrDataUrl") or "")
            ctx["whatsapp"] = {
                "status": wa.get("status") or "not connected",
                "session_id": wa.get("sessionId") or "",
                # Only an image data URL goes into <img src>.
                "qr": qr if qr.startswith("data:image/") else "",
            }
        except ArthaError as exc:
            ctx["whatsapp_error"] = str(exc)
        if ctx["is_sales"]:
            config = _sales_defaults(hire.agent)
            try:
                saved = artha_client.get_sales_config(link.artha_customer_id) or {}
                for key in ("persona", "product", "icp", "schedule", "whatsapp"):
                    if isinstance(saved.get(key), dict):
                        config[key] = {
                            **config[key],
                            **{
                                k: v
                                for k, v in saved[key].items()
                                if v not in (None, "")
                            },
                        }
                config["enabled"] = bool(saved.get("enabled", False))
            except ArthaError as exc:
                ctx["sales_error"] = str(exc)
            if not config["whatsapp"].get("sessionId"):
                config["whatsapp"]["sessionId"] = ctx.get("whatsapp", {}).get("session_id", "")
            config["icp"]["geography_text"] = "\n".join(
                config["icp"].get("geography") or []
            )
            config["icp"]["industries_text"] = "\n".join(
                config["icp"].get("industries") or []
            )
            ctx["sales"] = config
    return render(request, "admin/ai_agents/detail.html", ctx)


@require_POST
def ai_agents_action(request, hire_id):
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    action = request.POST.get("action")
    try:
        if action == "retry" and hire.status in ("failed", "pending"):
            hire = ai_agents.retry_hire(hire)
        elif action == "renew" and hire.artha_hire_id:
            hire = ai_agents.renew_hire(hire)
        elif action == "stop" and hire.artha_hire_id and hire.status == "active":
            hire = ai_agents.stop_hire(hire)
        else:
            messages.error(request, "That action is not available for this hire.")
            return redirect("admin_ai_agents_detail", hire_id=hire.pk)
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return redirect("admin_ai_agents_detail", hire_id=hire.pk)
    AdminActivityLog.log(
        f"AI agent hire {action}",
        "ArthaAgentHire",
        hire.pk,
        details=f"{hire.request_id} {hire.artha_agent_id} -> {hire.status}",
        request=request,
    )
    if hire.status == "pending" or hire.status == "failed":
        messages.warning(
            request, f"Not sent yet: {hire.error or 'Artha did not answer'}"
        )
    else:
        messages.success(request, f"Done. Status: {hire.get_status_display()}.")
    return redirect("admin_ai_agents_detail", hire_id=hire.pk)


@require_POST
def ai_agents_sales_config(request, hire_id):
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    link = ArthaCustomerLink.objects.filter(agent_id=hire.agent_id).first()
    if not link:
        messages.error(
            request, "This agent has no Artha customer yet (the hire was never sent)."
        )
        return redirect("admin_ai_agents_detail", hire_id=hire.pk)
    p = request.POST
    body = {
        "enabled": p.get("enabled") == "on",
        "persona": {
            k: p.get(f"persona_{k}", "").strip()[:200]
            for k in ("name", "company", "role", "tone", "website")
        },
        "product": {
            "name": p.get("product_name", "").strip()[:200],
            "description": p.get("product_description", "").strip()[:2000],
            "goal": p.get("product_goal", "").strip()[:200],
            "bookingUrl": p.get("product_bookingUrl", "").strip()[:300],
        },
        "icp": {
            "geography": _lines(p.get("icp_geography")),
            "industries": _lines(p.get("icp_industries")),
        },
        "schedule": {
            k: p.get(f"schedule_{k}", "").strip()[:40]
            for k in ("quietStart", "quietEnd", "timezone")
        },
    }
    session_id = p.get("whatsapp_sessionId", "").strip()[:100]
    if session_id:
        body["whatsapp"] = {"enabled": True, "sessionId": session_id}
    try:
        artha_client.update_sales_config(link.artha_customer_id, body)
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return redirect("admin_ai_agents_detail", hire_id=hire.pk)
    AdminActivityLog.log(
        "AI agent Arjun setup saved",
        "ArthaAgentHire",
        hire.pk,
        details=f"agent #{hire.agent_id} enabled={body['enabled']}",
        request=request,
    )
    messages.success(request, "Arjun settings saved in Artha.")
    return redirect("admin_ai_agents_detail", hire_id=hire.pk)


@require_POST
def ai_agents_whatsapp(request, hire_id):
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    link = ArthaCustomerLink.objects.filter(agent_id=hire.agent_id).first()
    if not link:
        messages.error(
            request, "This agent has no Artha customer yet (the hire was never sent)."
        )
        return redirect("admin_ai_agents_detail", hire_id=hire.pk)
    try:
        artha_client.whatsapp_connect(link.artha_customer_id)
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return redirect("admin_ai_agents_detail", hire_id=hire.pk)
    AdminActivityLog.log(
        "AI agent WhatsApp connect started", "Agent", hire.agent_id, request=request
    )
    messages.success(
        request, "WhatsApp session started. Share the QR below with the agent to scan."
    )
    return redirect("admin_ai_agents_detail", hire_id=hire.pk)


@require_POST
def ai_agents_assign(request):
    """Admin assigns an AI agent to one insurance agent (from the agent page), flag or not."""
    admin_id = _get_admin_from_session(request)
    agent = get_object_or_404(Agent, pk=request.POST.get("agent_id") or 0)
    artha_id = request.POST.get("artha_agent_id", "")
    try:
        days = int(request.POST.get("days") or 0)
    except ValueError:
        days = 0
    if artha_id not in artha_client.ARTHA_AGENT_IDS or not 1 <= days <= MAX_ASSIGN_DAYS:
        messages.error(request, "Choose an AI agent and a number of days (1 to 3650).")
        return redirect("admin_agents_manage", id=agent.pk)
    hire, _ = ai_agents.request_hire(
        agent, artha_id, days, "admin", f"admin-{uuid.uuid4().hex}", admin_id=admin_id
    )
    AdminActivityLog.log(
        "Admin assigned AI agent",
        "Agent",
        agent.pk,
        details=f"{artha_id} for {days} days ({hire.request_id})",
        request=request,
    )
    messages.success(
        request,
        f"{artha_id} assigned. It is sent to Artha now; status is on Admin → AI Agents.",
    )
    return redirect("admin_agents_manage", id=agent.pk)
