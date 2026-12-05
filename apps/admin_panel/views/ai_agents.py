"""Admin → AI Agents: the sales team's console for Artha AI agents (managed service).

Tabs: Overview (numbers, wallet, expiring, failures), Hires (filters, CSV), Orders (online
purchases, payment recovery), Requests (sales tickets, assign from a ticket), Activity (admin
actions, Artha API errors, wallet ledger) and Settings (self-hire switch, prices, wallet alert,
connection test, sync / retry). Per hire: usage vs limits, Arjun setup and the WhatsApp QR.
Assigning an agent works whatever the ai_agents_self_hire flag says.
"""

import csv
import datetime
import json
import logging
import uuid

from django.conf import settings
from django.contrib import messages
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.admin_panel.auth import _get_admin_from_session
from apps.admin_panel.models import AdminActivityLog, ContactSubmission
from apps.agents.models import Agent, AiAgentOrder, ArthaAgentHire, ArthaCustomerLink
from apps.agents.services import ai_agents, artha_client
from apps.agents.services.artha_client import ArthaError

logger = logging.getLogger(__name__)

AGENT_CHOICES = [
    (artha_id, "Full AI team" if name == "team" else f"{name.title()} ({artha_id})")
    for name, artha_id in artha_client.AGENT_MAP.items()
]
AGENT_LABELS = dict(AGENT_CHOICES)
MAX_ASSIGN_DAYS = 3650
# (key, label, one line on what the tab is for)
TABS = (
    ("overview", "Overview", "What needs your action today, and how the AI agents business is doing."),
    ("hires", "Hired agents", "Every AI agent given to an insurance agent: filter, renew, stop or export to CSV."),
    ("orders", "Online payments", "AI agents bought online with Razorpay. Recover a payment that did not go through."),
    ("requests", "Sales requests", "Insurance agents who asked for an AI agent. Assign one straight from the request."),
    ("grant", "Give free / trial", "Give AI agents to many insurance agents at once, free or as a trial."),
    ("activity", "Logs", "What admins changed, Artha API errors and the Artha wallet history."),
    ("settings", "Settings", "Self-hire switch, prices, low wallet alert and the Artha connection."),
)
TAB_KEYS = {key for key, _, _ in TABS}
REQUEST_SUBJECT = "AI Agent:"
EXPIRING_DAYS = 7


def _lines(value, limit=20):
    return [
        line.strip()[:200] for line in str(value or "").splitlines() if line.strip()
    ][:limit]


ME_CACHE_KEY = "artha:partner-me"


def _connection(wallet_alert):
    """Artha status for the page header. Cached 60 s: every tab click used to call Artha."""
    connection = {
        "configured": artha_client.is_configured(),
        "base_url": artha_client.get_config()["base_url"],
    }
    if not connection["configured"]:
        return connection
    status = cache.get(ME_CACHE_KEY)
    if status is None:
        try:
            status = {"me": artha_client.me() or {}}
        except ArthaError as exc:
            status = {"error": str(exc)}
        cache.set(ME_CACHE_KEY, status, 60)
    connection.update(status)
    balance = connection.get("me", {}).get("walletBalance")
    connection["wallet_low"] = isinstance(balance, (int, float)) and balance < wallet_alert
    return connection


def _posted_limits(post):
    return {key: post.get(f"limit_{key}") for key in ai_agents.LIMIT_AGENTS}


def _back(request, default="overview"):
    tab = request.POST.get("tab") or default
    return redirect(
        f"{reverse('admin_ai_agents')}?tab={tab if tab in TAB_KEYS else default}"
    )


def _log(request, action, model_type=None, model_id=None, details=None):
    AdminActivityLog.log(action, model_type, model_id, details=details, request=request)


# ── tabs ──


def _hires_queryset(request):
    f = {
        k: request.GET.get(k, "").strip()
        for k in ("status", "agent", "source", "q", "expiring")
    }
    qs = ArthaAgentHire.objects.select_related("agent")
    if f["status"] in dict(ArthaAgentHire.STATUS_CHOICES):
        qs = qs.filter(status=f["status"])
    if f["agent"] in artha_client.ARTHA_AGENT_IDS:
        qs = qs.filter(artha_agent_id=f["agent"])
    if f["source"] in dict(ArthaAgentHire.SOURCE_CHOICES):
        qs = qs.filter(source=f["source"])
    if f["expiring"] == "1":
        qs = qs.filter(
            status="active",
            ends_at__lte=datetime.datetime.now()
            + datetime.timedelta(days=EXPIRING_DAYS),
        )
    if f["q"]:
        cond = (
            Q(agent__fullname__icontains=f["q"])
            | Q(agent__email__icontains=f["q"])
            | Q(agent__mobile__icontains=f["q"])
            | Q(request_id__icontains=f["q"])
        )
        if f["q"].isdigit():
            cond |= Q(agent_id=int(f["q"]))
        qs = qs.filter(cond)
    return qs.order_by("-created_at"), f


def _overview_ctx(request):
    now = datetime.datetime.now()
    soon = now + datetime.timedelta(days=EXPIRING_DAYS)
    hires = ArthaAgentHire.objects
    active = hires.filter(status="active")
    paid = AiAgentOrder.objects.filter(status="paid")
    month_ago = now - datetime.timedelta(days=30)
    revenue_all = paid.aggregate(s=Sum("amount_paise"))["s"] or 0
    revenue_30 = (
        paid.filter(fulfilled_at__gte=month_ago).aggregate(s=Sum("amount_paise"))["s"]
        or 0
    )
    by_agent = dict(active.values_list("artha_agent_id").annotate(n=Count("id")))
    by_source = dict(active.values_list("source").annotate(n=Count("id")))
    return {
        "expiring_count": active.filter(ends_at__lte=soon).count(),
        "agents_served": active.values("agent_id").distinct().count(),
        "by_agent": [(k, label, by_agent.get(k, 0)) for k, label in AGENT_CHOICES],
        "by_source": [
            (label, by_source.get(key, 0))
            for key, label in ArthaAgentHire.SOURCE_CHOICES
        ],
        "revenue_all": revenue_all / 100,
        "revenue_30": revenue_30 / 100,
        "orders_paid": paid.count(),
        "orders_waiting": AiAgentOrder.objects.filter(
            status="pending", created_at__lte=now - datetime.timedelta(hours=1)
        ).count(),
        "expiring": active.filter(ends_at__lte=soon)
        .select_related("agent")
        .order_by("ends_at")[:15],
        "problems": hires.filter(status__in=("failed", "pending"))
        .select_related("agent")
        .order_by("-updated_at")[:15],
        "new_this_month": hires.filter(created_at__gte=month_ago).count(),
    }


def _hires_ctx(request):
    qs, filters = _hires_queryset(request)
    page_obj = Paginator(qs, 25).get_page(request.GET.get("page", 1))
    for hire in page_obj:
        hire.limits_text = ai_agents.limits_text(hire.limits)
    return {
        "page_obj": page_obj,
        "filters": filters,
        "status_choices": ArthaAgentHire.STATUS_CHOICES,
        "source_choices": ArthaAgentHire.SOURCE_CHOICES,
    }


def _orders_ctx(request):
    status = request.GET.get("status", "").strip()
    q = request.GET.get("q", "").strip()
    qs = (
        AiAgentOrder.objects.select_related("agent")
        .prefetch_related("hires")
        .order_by("-created_at")
    )
    if status in dict(AiAgentOrder.STATUS_CHOICES):
        qs = qs.filter(status=status)
    if q:
        cond = (
            Q(razorpay_order_id__icontains=q)
            | Q(razorpay_payment_id__icontains=q)
            | Q(agent__fullname__icontains=q)
        )
        if q.isdigit():
            cond |= Q(agent_id=int(q))
        qs = qs.filter(cond)
    return {
        "page_obj": Paginator(qs, 25).get_page(request.GET.get("page", 1)),
        "filters": {"status": status, "q": q},
        "status_choices": AiAgentOrder.STATUS_CHOICES,
    }


def _requests_qs():
    return ContactSubmission.objects.filter(
        agent_id__isnull=False, subject__startswith=REQUEST_SUBJECT
    )


def _guess_agent(subject):
    """'AI Agent: Arjun - Sales Lead Generation' -> 'sales' (the assign form's default)."""
    text = subject.lower()
    if "team" in text:
        return "team"
    return next(
        (artha_id for name, artha_id in artha_client.AGENT_MAP.items() if name in text),
        "",
    )


def _requests_ctx(request):
    status = request.GET.get("status", "open").strip()
    qs = _requests_qs().order_by("-created_at")
    if status == "open":
        qs = qs.filter(status__in=("pending", "in_progress"))
    elif status in dict(ContactSubmission.STATUS_CHOICES):
        qs = qs.filter(status=status)
    page = Paginator(qs, 25).get_page(request.GET.get("page", 1))
    agents = Agent.objects.in_bulk({t.agent_id for t in page})
    for ticket in page:
        ticket.padosi_agent = agents.get(ticket.agent_id)
        ticket.guess = _guess_agent(ticket.subject)
    return {
        "page_obj": page,
        "filters": {"status": status},
        "ticket_status_choices": ContactSubmission.STATUS_CHOICES,
    }


def _activity_ctx(request):
    ctx = {
        "admin_log": AdminActivityLog.objects.filter(
            Q(model_type="ArthaAgentHire")
            | Q(model_type="AiAgentOrder")
            | Q(action__icontains="AI agent")
        ).order_by("-created_at")[:50],
        "severity": request.GET.get("severity", "error"),
    }
    if not artha_client.is_configured():
        return ctx
    try:
        params = {"limit": 50}
        if ctx["severity"] in ("info", "warn", "error"):
            params["severity"] = ctx["severity"]
        ctx["artha_activity"] = artha_client.activity(**params).get("items") or []
    except (ArthaError, AttributeError) as exc:
        ctx["artha_activity_error"] = str(exc)
    try:
        ctx["ledger"] = [
            dict(
                row,
                amount=(row.get("amountPaise") or 0) / 100,
                balance=(row["balanceAfterPaise"] / 100)
                if row.get("balanceAfterPaise") is not None
                else None,
            )
            for row in (artha_client.ledger(limit=50).get("items") or [])
        ]
    except (ArthaError, AttributeError) as exc:
        ctx["ledger_error"] = str(exc)
    return ctx


def _settings_ctx(request):
    from apps.home.models import SiteSetting

    override = SiteSetting.get_value(ai_agents.PRICING_SETTING_KEY, None)
    catalog = ai_agents.catalog()
    return {
        "pricing_override": json.dumps(override, indent=2)
        if isinstance(override, dict) and override
        else "",
        "pricing_source": "Padosi override"
        if isinstance(override, dict) and override.get("agents")
        else "Artha catalog",
        "price_table": [
            (label, ai_agents.price_options(artha_id, catalog))
            for artha_id, label in AGENT_CHOICES
        ],
        "env_check": artha_client.env_diagnostics(),
    }


def _grant_agents_qs(params):
    """Insurance agents matching the Give / Trial filters (same filters on the list and on 'all')."""
    q = (params.get("q") or "").strip()
    status = (params.get("status") or "active").strip()
    missing = (params.get("missing") or "").strip()
    qs = Agent.objects.all()
    if status != "all":
        qs = qs.filter(status=status)
    if q:
        cond = Q(fullname__icontains=q) | Q(email__icontains=q) | Q(mobile__icontains=q) | Q(agent_pincode=q)
        if q.isdigit():
            cond |= Q(pk=int(q))
        qs = qs.filter(cond)
    if missing in artha_client.ARTHA_AGENT_IDS:
        # Only agents who never had this AI agent (or whose earlier one is over).
        qs = qs.exclude(pk__in=ArthaAgentHire.objects.filter(
            artha_agent_id=missing, status__in=("pending", "active")).values("agent_id"))
    return qs.order_by("-id"), {"q": q, "status": status, "missing": missing}


def _grant_ctx(request):
    qs, filters = _grant_agents_qs(request.GET)
    page = Paginator(qs.only("id", "fullname", "email", "mobile", "status", "plan_type"), 50).get_page(request.GET.get("page", 1))
    ids = [a.pk for a in page]
    held = {}
    for agent_id, artha_id in ArthaAgentHire.objects.filter(agent_id__in=ids, status__in=("pending", "active")).values_list("agent_id", "artha_agent_id"):
        held.setdefault(agent_id, []).append(AGENT_LABELS.get(artha_id, artha_id))
    for a in page:
        a.ai_held = held.get(a.pk, [])
    statuses = list(Agent.objects.order_by().values_list("status", flat=True).distinct()[:20])
    return {"page_obj": page, "filters": filters, "agent_statuses": statuses,
            "trial_count": ArthaAgentHire.objects.filter(source="trial", status="active").count()}


TAB_CONTEXT = {
    "overview": _overview_ctx,
    "hires": _hires_ctx,
    "orders": _orders_ctx,
    "requests": _requests_ctx,
    "grant": _grant_ctx,
    "activity": _activity_ctx,
    "settings": _settings_ctx,
}


def ai_agents_index(request):
    tab = request.GET.get("tab", "overview")
    tab = tab if tab in TAB_CONTEXT else "overview"
    if tab == "hires" and request.GET.get("export") == "csv":
        return _hires_csv(request)
    by_status = dict(
        ArthaAgentHire.objects.values_list("status").annotate(n=Count("id")).order_by()
    )
    wallet_alert = ai_agents.wallet_alert()
    ctx = {
        "tab": tab,
        "tabs": TABS,
        "tab_help": next(text for key, _, text in TABS if key == tab),
        "connection": _connection(wallet_alert),
        "wallet_alert": wallet_alert,
        "self_hire_on": ai_agents.self_hire_enabled(),
        "agent_choices": AGENT_CHOICES,
        "by_status": {key: by_status.get(key, 0) for key, _ in ArthaAgentHire.STATUS_CHOICES},
        "open_requests": _requests_qs().filter(status__in=("pending", "in_progress")).count(),
        **TAB_CONTEXT[tab](request),
    }
    return render(request, "admin/ai_agents/index.html", ctx)


def _csv_cell(value):
    # Spreadsheets run cells that start with = + - @ as formulas (CSV injection).
    text = "" if value is None else str(value)
    return f"'{text}" if text[:1] in ("=", "+", "-", "@") else text


def _hires_csv(request):
    qs, _ = _hires_queryset(request)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="ai-agent-hires-{datetime.date.today()}.csv"'
    )
    writer = csv.writer(response)
    writer.writerow(
        [
            "Hire #",
            "Insurance agent #",
            "Name",
            "Mobile",
            "AI agent",
            "Source",
            "Status",
            "Days",
            "Starts",
            "Ends",
            "Limits",
            "Request id",
            "Artha hire id",
            "Error",
            "Created",
        ]
    )
    for h in qs[:5000]:
        writer.writerow(
            [
                _csv_cell(v)
                for v in (
                    h.pk,
                    h.agent_id,
                    h.agent.fullname,
                    h.agent.mobile,
                    h.display_name,
                    h.get_source_display(),
                    h.get_status_display(),
                    h.days,
                    h.starts_at,
                    h.ends_at,
                    json.dumps(h.limits or {}),
                    h.request_id,
                    h.artha_hire_id,
                    h.error,
                    h.created_at,
                )
            ]
        )
    _log(
        request,
        "AI agent hires exported (CSV)",
        details=f"{min(qs.count(), 5000)} rows",
    )
    return response


# ── one hire ──


def _sales_defaults(agent):
    """Arjun's persona/product/ICP pre-filled from the insurance agent's own profile."""
    from apps.agents.services.agent_city import resolve_agent_city

    try:
        city = resolve_agent_city(agent) or ""  # the label adds "+9 more", which is no place to search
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


def _hire_tabs(hire):
    """(key, label) of the tabs this hire's page has: Arjun and Email only where the sales agent is hired."""
    tabs = [("overview", "Overview"), ("usage", "Activity & limits"), ("whatsapp", "WhatsApp")]
    if hire.artha_agent_id in ("sales", "team"):
        tabs += [("arjun", "Arjun setup"), ("email", "Email")]
    return tabs


def _hire_page(hire, tab="overview"):
    return redirect(f"{reverse('admin_ai_agents_detail', args=[hire.pk])}?tab={tab}")


def _whatsapp_ctx(ctx, link):
    try:
        ctx["wa_sessions"] = ai_agents.whatsapp_sessions(artha_client.whatsapp_status(link.artha_customer_id))
    except ArthaError as exc:
        ctx["whatsapp_error"] = str(exc)


def _sales_ctx(ctx, hire, link):
    """Arjun's saved settings over the defaults from the agent's own profile; a failed read keeps the defaults."""
    config = _sales_defaults(hire.agent)
    try:
        # Artha answers {config, channels}
        saved = (artha_client.get_sales_config(link.artha_customer_id) or {}).get("config") or {}
        for key in ("persona", "product", "icp", "schedule", "whatsapp"):
            if isinstance(saved.get(key), dict):
                config[key] = {**config[key], **{k: v for k, v in saved[key].items() if v not in (None, "")}}
        config["enabled"] = bool(saved.get("enabled", False))
        email = saved.get("email") or {}
        config["mailbox_on"] = bool(email.get("enabled") and email.get("integrationId"))
    except ArthaError as exc:
        ctx["sales_error"] = str(exc)
    if not config["whatsapp"].get("sessionId") and ctx.get("wa_sessions"):
        config["whatsapp"]["sessionId"] = ctx["wa_sessions"][0]["id"]
    config["icp"]["geography_text"] = "\n".join(config["icp"].get("geography") or [])
    config["icp"]["industries_text"] = "\n".join(config["icp"].get("industries") or [])
    ctx["sales"] = config


def _usage_ctx(ctx, hire, link):
    """What the client used against its limits, and what its AI team did (both live from Artha)."""
    if hire.artha_hire_id:
        try:
            ctx["usage_rows"] = ai_agents.usage_rows(artha_client.hire_usage(hire.artha_hire_id), hire.limits or {})
        except ArthaError as exc:
            ctx["usage_error"] = str(exc)
    if link:
        try:
            pipeline = artha_client.get_pipeline(link.artha_customer_id)
            ctx["funnel"] = pipeline.get("funnel") if isinstance(pipeline.get("funnel"), dict) else {}
            ctx["today"] = pipeline.get("today") if isinstance(pipeline.get("today"), dict) else {}
        except ArthaError as exc:
            ctx["activity_error"] = str(exc)
    ctx["limit_fields"] = [
        (key, ai_agents.LIMIT_LABELS[key], (hire.limits or {}).get(key, ""))
        for key, agents in ai_agents.LIMIT_AGENTS.items()
        if hire.artha_agent_id in agents
    ]


def ai_agents_detail(request, hire_id):
    hire = get_object_or_404(ArthaAgentHire.objects.select_related("agent", "order"), pk=hire_id)
    link = ArthaCustomerLink.objects.filter(agent_id=hire.agent_id).first()
    tabs = _hire_tabs(hire)
    tab = request.GET.get("tab", "overview")
    tab = tab if tab in dict(tabs) else "overview"
    ctx = {
        "hire": hire,
        "link": link,
        "agent": hire.agent,
        "tab": tab,
        "tabs": tabs,
        "is_sales": hire.artha_agent_id in ("sales", "team"),
        "is_whatsapp": hire.artha_agent_id in ("whatsapp", "team"),
        "days_left": (hire.ends_at - datetime.datetime.now()).days if hire.ends_at else None,
    }
    if tab == "overview":
        ctx["other_hires"] = (
            ArthaAgentHire.objects.filter(agent_id=hire.agent_id).exclude(pk=hire.pk).order_by("-created_at")[:20]
        )
        ctx["history"] = AdminActivityLog.objects.filter(model_type="ArthaAgentHire", model_id=hire.pk).order_by(
            "-created_at"
        )[:20]
    elif tab == "usage":
        _usage_ctx(ctx, hire, link)
    elif link:
        if tab in ("whatsapp", "arjun"):  # Arjun's form pre-fills the WhatsApp number it sends from
            _whatsapp_ctx(ctx, link)
        if tab == "whatsapp" and ctx["is_whatsapp"]:
            try:
                ctx["assistant"] = artha_client.get_whatsapp_assistant(link.artha_customer_id) or {}
            except ArthaError as exc:
                ctx["assistant_error"] = str(exc)
        if tab in ("arjun", "email"):
            _sales_ctx(ctx, hire, link)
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
        elif action == "set_limits":
            return _set_limits(request, hire)
        else:
            messages.error(request, "That action is not available for this hire.")
            return _hire_page(hire)
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return _hire_page(hire)
    _log(
        request,
        f"AI agent hire {action}",
        "ArthaAgentHire",
        hire.pk,
        f"{hire.request_id} {hire.artha_agent_id} -> {hire.status}",
    )
    cache.delete(f"artha:agent-status:{hire.agent_id}")
    if hire.status in ("pending", "failed"):
        messages.warning(
            request, f"Not sent yet: {hire.error or 'Artha did not answer'}"
        )
    else:
        messages.success(request, f"Done. Status: {hire.get_status_display()}.")
    if request.POST.get("tab"):
        return _back(request)
    return _hire_page(hire)


def _set_limits(request, hire):
    """Our limits for this client: sent to Artha first (it stops the work at a limit), then kept here."""
    before = hire.limits or {}
    limits = ai_agents.limits_for(hire.artha_agent_id, _posted_limits(request.POST))
    enforced = True
    if hire.artha_hire_id:
        try:
            artha_client.set_hire_limits(hire.artha_hire_id, limits)
        except ArthaError as exc:
            if exc.status != 404:  # nothing saved: a limit shown here but not in force would mislead
                messages.error(request, f"Limits not saved: {exc}")
                return _hire_page(hire, "usage")
            enforced = False  # an Artha version without this route: keep our copy, say it is not in force
    hire.limits = limits
    hire.save(update_fields=["limits", "updated_at"])
    _log(request, "AI agent limits changed", "ArthaAgentHire", hire.pk, f"{before} -> {hire.limits}")
    cache.delete(f"artha:agent-status:{hire.agent_id}")
    if not enforced:
        messages.warning(request, "Limits saved here, but this Artha server cannot enforce them yet. Update Artha, then save again.")
    elif limits:
        messages.success(request, "Limits saved. The AI agent stops at a limit until it resets.")
    else:
        messages.success(request, "Limits removed: only Artha's own caps apply now.")
    return _hire_page(hire, "usage")


@require_POST
def ai_agents_sales_config(request, hire_id):
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    link = _customer_link(request, hire)
    if not link:
        return _hire_page(hire, "arjun")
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
        return _hire_page(hire, "arjun")
    _log(
        request,
        "AI agent Arjun setup saved",
        "ArthaAgentHire",
        hire.pk,
        f"agent #{hire.agent_id} enabled={body['enabled']}",
    )
    messages.success(request, "Arjun settings saved in Artha.")
    return _hire_page(hire, "arjun")


def _customer_link(request, hire):
    """The agent's Artha customer, or None with a message when the hire never reached Artha."""
    link = ArthaCustomerLink.objects.filter(agent_id=hire.agent_id).first()
    if not link:
        messages.error(
            request, "This agent has no Artha customer yet (the hire was never sent)."
        )
    return link


@require_POST
def ai_agents_whatsapp_assistant(request, hire_id):
    """Saarthi on her own: switch the AI replies on the agent's WhatsApp on or off."""
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    link = _customer_link(request, hire)
    if not link:
        return _hire_page(hire, "whatsapp")
    on = request.POST.get("enabled") == "on"
    body = {"enabled": on, "instructions": request.POST.get("instructions", "").strip()[:8000]}
    try:
        artha_client.update_whatsapp_assistant(link.artha_customer_id, body)
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return _hire_page(hire, "whatsapp")
    _log(request, "AI agent Saarthi replies " + ("on" if on else "off"), "ArthaAgentHire", hire.pk,
         f"agent #{hire.agent_id}")
    messages.success(request, "Saarthi now answers the agent's WhatsApp chats." if on
                     else "Saarthi's WhatsApp replies are off.")
    return _hire_page(hire, "whatsapp")


@require_POST
def ai_agents_mailbox(request, hire_id):
    """Connect the agent's own mailbox so the sales agent can email leads. The password is not stored here."""
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    link = _customer_link(request, hire)
    if not link:
        return _hire_page(hire, "email")
    p = request.POST
    if p.get("use_padosi"):
        return _padosi_mailbox(request, hire, link)
    body = {
        k: p.get(k, "").strip()[:200]
        for k in ("host", "username", "password", "fromAddress", "fromName")
    }
    if not all(body[k] for k in ("host", "username", "password", "fromAddress")):
        messages.error(request, "Fill in the mail server, login, password and From address.")
        return _hire_page(hire, "email")
    try:
        body["port"] = int(p.get("port") or 587)
    except ValueError:
        messages.error(request, "Port must be a number, like 587.")
        return _hire_page(hire, "email")
    try:
        artha_client.connect_mailbox(link.artha_customer_id, body)
    except ArthaError as exc:
        messages.error(request, f"Mailbox not connected: {exc}")
        return _hire_page(hire, "email")
    _log(
        request,
        "AI agent mailbox connected",
        "ArthaAgentHire",
        hire.pk,
        f"agent #{hire.agent_id} from {body['fromAddress']} via {body['host']}",
    )
    messages.success(request, f"Mailbox connected: the sales agent now emails from {body['fromAddress']}.")
    return _hire_page(hire, "email")


def _padosi_mailbox(request, hire, link):
    """The agent's sales emails go out from our verified PadosiAgent sender, in the agent's name; leads'
    replies go straight to the agent's own inbox. No agent password is needed and HTTPS is never blocked."""
    api_key = getattr(settings, "BREVO_API_KEY", "").strip()
    if not api_key:
        messages.error(request, "BREVO_API_KEY is not set on this server, so PadosiAgent email cannot be used.")
        return _hire_page(hire, "email")
    agent = hire.agent
    body = {
        "apiKey": api_key,
        "fromAddress": getattr(settings, "BREVO_FROM_EMAIL", "noreply@padosiagent.com"),
        "fromName": f"{agent.fullname or 'Your agent'} · PadosiAgent"[:100],
    }
    if agent.email:
        body["replyTo"] = agent.email
    try:
        artha_client.connect_brevo_mailbox(link.artha_customer_id, body)
    except ArthaError as exc:
        messages.error(request, f"Mailbox not connected: {exc}")
        return _hire_page(hire, "email")
    _log(
        request,
        "AI agent mailbox connected",
        "ArthaAgentHire",
        hire.pk,
        f"agent #{hire.agent_id} via PadosiAgent email, replies to {agent.email or 'nobody'}",
    )
    messages.success(
        request,
        f"Connected for testing: the sales agent emails as {body['fromName']} from {body['fromAddress']}, "
        f"at most 5 an hour; replies go to {agent.email or 'no inbox (the agent has no email)'}.",
    )
    return _hire_page(hire, "email")


def _connect_cloud_whatsapp(request, hire, link):
    """The agent's own number on the official WhatsApp Cloud API. The token goes to Artha only, never stored here."""
    p = request.POST
    token = p.get("access_token", "").strip()
    phone_id = p.get("phone_number_id", "").strip()
    waba_id = p.get("waba_id", "").strip()
    if not (20 <= len(token) <= 1000 and phone_id.isdigit() and (not waba_id or waba_id.isdigit())):
        messages.error(request, "Paste the access token, and the phone number ID (digits only) from WhatsApp Manager.")
        return _hire_page(hire, "whatsapp")
    body = {"accessToken": token, "phoneNumberId": phone_id[:30]}
    if waba_id:
        body["wabaId"] = waba_id[:30]
    try:
        session = artha_client.whatsapp_connect_cloud(link.artha_customer_id, body)
    except ArthaError as exc:
        messages.error(request, f"WhatsApp not connected: {exc}")
        return _hire_page(hire, "whatsapp")
    _log(request, "AI agent WhatsApp Cloud API connected", "ArthaAgentHire", hire.pk, f"agent #{hire.agent_id} phone number ID {phone_id}")
    cache.delete(f"artha:agent-status:{hire.agent_id}")
    phone = (session or {}).get("phone")
    messages.success(request, f"WhatsApp connected on the Cloud API{f' ({phone})' if phone else ''}. Arjun and Saarthi now send from this number.")
    return _hire_page(hire, "whatsapp")


@require_POST
def ai_agents_whatsapp(request, hire_id):
    hire = get_object_or_404(ArthaAgentHire, pk=hire_id)
    link = _customer_link(request, hire)
    if not link:
        return _hire_page(hire, "whatsapp")
    p = request.POST
    if "phone_number_id" in p:
        return _connect_cloud_whatsapp(request, hire, link)
    try:
        artha_client.whatsapp_connect(link.artha_customer_id)
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return _hire_page(hire, "whatsapp")
    _log(
        request,
        "AI agent WhatsApp connect started",
        "ArthaAgentHire",
        hire.pk,
        f"agent #{hire.agent_id}",
    )
    cache.delete(f"artha:agent-status:{hire.agent_id}")
    messages.success(
        request,
        "WhatsApp session started. Reload in a few seconds for the QR, then share it with the agent.",
    )
    return _hire_page(hire, "whatsapp")


@require_POST
def ai_agents_assign(request):
    """Admin assigns an AI agent to one insurance agent (agent page or a request ticket), flag or not."""
    admin_id = _get_admin_from_session(request)
    agent = get_object_or_404(Agent, pk=request.POST.get("agent_id") or 0)
    ticket = ContactSubmission.objects.filter(
        pk=request.POST.get("ticket_id") or 0, agent_id=agent.pk
    ).first()
    artha_id = request.POST.get("artha_agent_id", "")
    try:
        days = int(request.POST.get("days") or 0)
    except ValueError:
        days = 0
    back = (
        _back(request, "requests")
        if ticket
        else redirect("admin_agents_manage", id=agent.pk)
    )
    if artha_id not in artha_client.ARTHA_AGENT_IDS or not 1 <= days <= MAX_ASSIGN_DAYS:
        messages.error(request, "Choose an AI agent and a number of days (1 to 3650).")
        return back
    hire, _ = ai_agents.request_hire(
        agent, artha_id, days, "admin", f"admin-{uuid.uuid4().hex}",
        limits=ai_agents.limits_for(artha_id, _posted_limits(request.POST)), admin_id=admin_id,
    )
    if ticket and ticket.status == "pending":
        ticket.status = "in_progress"
        ticket.save(update_fields=["status", "updated_at"])
    _log(
        request,
        "Admin assigned AI agent",
        "ArthaAgentHire",
        hire.pk,
        f"agent #{agent.pk}: {artha_id} for {days} days, limits {hire.limits or 'none'} ({hire.request_id})"
        + (f" from ticket {ticket.reference_id}" if ticket else ""),
    )
    messages.success(
        request,
        f"{AGENT_LABELS.get(artha_id, artha_id)} assigned to {agent.fullname}. It is sent to Artha now.",
    )
    return back


# ── orders ──


@require_POST
def ai_agents_order_verify(request, order_id):
    """Recover a paid order the browser and webhook missed: checks the payment with Razorpay."""
    order = get_object_or_404(AiAgentOrder, pk=order_id)
    payment_id = request.POST.get("payment_id", "").strip()[:100]
    try:
        order, fulfilled = ai_agents.fulfil_ai_agent_order(
            order.razorpay_order_id, payment_id
        )
    except ai_agents.AiAgentPaymentRejected as exc:
        messages.error(request, f"Not fulfilled: {exc}")
        return _back(request, "orders")
    _log(
        request,
        "AI agent order verified by admin",
        "AiAgentOrder",
        order.pk,
        f"{order.razorpay_order_id} payment {payment_id} fulfilled={fulfilled}",
    )
    messages.success(
        request,
        "Payment verified; the AI agent is being hired."
        if fulfilled
        else "This order was already paid.",
    )
    return _back(request, "orders")


# ── maintenance and settings ──


@require_POST
def ai_agents_sync(request):
    """Sync now (send pending, pull Artha changes) or retry every failed hire."""
    if not artha_client.is_configured():
        messages.error(request, "ARTHA_PARTNER_KEY is not set on this server.")
        return _back(request, "settings")
    action = request.POST.get("action")
    try:
        if action == "retry_failed":
            failed = list(
                ArthaAgentHire.objects.filter(status="failed").order_by("created_at")[
                    :50
                ]
            )
            done = sum(
                1 for hire in failed if ai_agents.retry_hire(hire).status == "active"
            )
            summary = f"{done} of {len(failed)} failed hires are active now."
        else:
            sent = ai_agents.retry_due_hires()
            updated = ai_agents.sync_from_artha()
            summary = (
                f"Sent {sent} pending hire(s); {updated} hire(s) updated from Artha."
            )
    except ArthaError as exc:
        messages.error(request, f"Artha: {exc}")
        return _back(request, "settings")
    cache.delete(ME_CACHE_KEY)  # the wallet may have changed
    _log(request, f"AI agents {action or 'sync'} run by admin", details=summary)
    messages.success(request, summary)
    return _back(request, "settings")


@require_POST
def ai_agents_settings_save(request):
    from apps.admin_panel.services.feature_flags import set_feature_flag_status
    from apps.home.models import SiteSetting

    section = request.POST.get("section")
    if section == "self_hire":
        on = request.POST.get("enabled") == "1"
        result = set_feature_flag_status(
            ai_agents.SELF_HIRE_FLAG, on, _get_admin_from_session(request), request
        )
        if result.get("success") is False:
            messages.error(
                request, result.get("message") or "Could not change the switch."
            )
        else:
            messages.success(
                request,
                f"Self-hire is {'ON: agents can pay online' if on else 'OFF: requests go to the sales team'}.",
            )
    elif section == "pricing":
        text = request.POST.get("pricing", "").strip()
        try:
            value = ai_agents.clean_pricing(json.loads(text)) if text else {}
        except (ValueError, TypeError) as exc:  # json.JSONDecodeError is a ValueError
            messages.error(request, f"Prices not saved: {exc}")
            return _back(request, "settings")
        SiteSetting.set_value(ai_agents.PRICING_SETTING_KEY, value, "pricing")
        cache.delete(ai_agents.CATALOG_CACHE_KEY)
        _log(
            request,
            "AI agent prices changed",
            details="override cleared" if not value else json.dumps(value)[:900],
        )
        messages.success(
            request,
            "Using Artha's prices again." if not value else "Padosi prices saved.",
        )
    elif section == "wallet_alert":
        try:
            amount = max(0, min(int(request.POST.get("wallet_alert") or 0), 10000000))
        except ValueError:
            messages.error(request, "Enter the alert amount in rupees.")
            return _back(request, "settings")
        SiteSetting.set_value(ai_agents.WALLET_ALERT_SETTING_KEY, amount, "pricing")
        _log(request, "AI agent wallet alert changed", details=f"₹{amount}")
        messages.success(request, f"Wallet alert set to ₹{amount}.")
    elif section == "test":
        cache.delete(ME_CACHE_KEY)
        try:
            me = artha_client.me() or {}
            messages.success(
                request,
                f"Connected to Artha as {me.get('name') or 'partner'}; wallet ₹{me.get('walletBalance')}.",
            )
        except ArthaError as exc:
            messages.error(request, f"Artha: {exc}")
    else:
        messages.error(request, "Unknown setting.")
    return _back(request, "settings")


# ── give / free trial to selected agents ──

def _grant_selection(post):
    """Agents picked by checkbox, by 'everyone matching the filter', or pasted ids / mobiles."""
    ids, not_found = set(), []
    for raw in post.getlist("agent_ids"):
        if str(raw).isdigit():
            ids.add(int(raw))
    tokens = [t for t in str(post.get("agent_list") or "").replace(",", " ").split() if t]
    for token in tokens[:GRANT_PASTE_LIMIT]:
        if token in ("+91", "091", "0091"):  # "+91 98..." pasted with a space
            continue
        digits = "".join(ch for ch in token if ch.isdigit())
        if len(digits) >= 10:
            found = list(Agent.objects.filter(mobile__endswith=digits[-10:]).values_list("pk", flat=True)[:2])
        elif digits and digits == token:
            found = list(Agent.objects.filter(pk=int(digits)).values_list("pk", flat=True))
        else:
            found = []
        if found:
            ids.update(found)
        else:
            not_found.append(token[:30])
    if post.get("all_matching") == "1":
        qs, _ = _grant_agents_qs(post)
        ids.update(qs.values_list("pk", flat=True)[: ai_agents.GRANT_MAX_AGENTS + 1])
    agents = list(Agent.objects.filter(pk__in=ids).order_by("fullname")[: ai_agents.GRANT_MAX_AGENTS + 1])
    return agents, not_found


GRANT_PASTE_LIMIT = 1000


@require_POST
def ai_agents_grant(request):
    """Give AI agents to selected insurance agents: a review page first, then the confirmed grant."""
    artha_ids = [a for a in dict.fromkeys(request.POST.getlist("artha_agent_ids")) if a in artha_client.ARTHA_AGENT_IDS]
    try:
        days = int(request.POST.get("days") or 0)
    except ValueError:
        days = 0
    source = "trial" if request.POST.get("kind", "trial") == "trial" else "admin"
    agents, not_found = _grant_selection(request.POST)
    errors = []
    if not artha_ids:
        errors.append("Choose at least one AI agent.")
    if not 1 <= days <= MAX_ASSIGN_DAYS:
        errors.append("Days must be 1 to 3650.")
    if not agents:
        errors.append("Select at least one insurance agent.")
    if len(agents) > ai_agents.GRANT_MAX_AGENTS:
        errors.append(f"At most {ai_agents.GRANT_MAX_AGENTS} agents at a time; narrow the filter.")
    if errors:
        for e in errors:
            messages.error(request, e)
        return _back(request, "grant")

    batch_id = request.POST.get("batch_id", "")
    if request.POST.get("confirm") == "1" and len(batch_id) == 32 and all(c in "0123456789abcdef" for c in batch_id):
        admin_id = _get_admin_from_session(request)
        created, skipped = ai_agents.grant_hires(agents, artha_ids, days, source, batch_id, admin_id=admin_id,
                                                 limits=_posted_limits(request.POST))
        _log(request, f"AI agents given ({'free trial' if source == 'trial' else 'admin'})", details=(
            f"batch {batch_id}: {', '.join(artha_ids)} for {days} days to {len(agents)} agent(s), "
            f"limits {ai_agents.limits_for('team', _posted_limits(request.POST)) or 'none'}; "
            f"{len(created)} new, {len(skipped)} skipped; agents {','.join(str(a.pk) for a in agents)[:600]}"))
        messages.success(request, f"{len(created)} AI agent hire(s) created and being sent to Artha; {len(skipped)} skipped (already had it).")
        return redirect(f"{reverse('admin_ai_agents')}?tab=hires&source={source}")

    # Review: who gets what, who is skipped, and what it costs the wallet.
    held = set(ArthaAgentHire.objects.filter(agent__in=agents, artha_agent_id__in=artha_ids, status__in=("pending", "active"))
               .values_list("agent_id", "artha_agent_id"))
    rows = [{"agent": a, "gets": [AGENT_LABELS[x] for x in artha_ids if (a.pk, x) not in held],
             "has": [AGENT_LABELS[x] for x in artha_ids if (a.pk, x) in held]} for a in agents]
    new_pairs = sum(len(r["gets"]) for r in rows)
    estimate = None
    if artha_client.is_configured():
        try:
            estimate = ai_agents.wholesale_estimate(artha_ids, days, 1)
            per = estimate["per_agent"]
            estimate["total"] = sum((per.get(x) or 0) for r in rows for x in artha_ids if (r["agent"].pk, x) not in held)
        except ArthaError as exc:
            messages.warning(request, f"Could not get Artha prices for the cost estimate: {exc}")
    return render(request, "admin/ai_agents/grant_review.html", {
        "rows": rows, "new_pairs": new_pairs, "not_found": not_found, "estimate": estimate,
        "artha_ids": artha_ids, "labels": [AGENT_LABELS[x] for x in artha_ids], "days": days, "source": source,
        "batch_id": uuid.uuid4().hex, "agent_ids": [a.pk for a in agents],
        # 'team' takes every limit, so this is everything the admin typed (cleaned).
        "limits": ai_agents.limits_for("team", _posted_limits(request.POST)),
    })
