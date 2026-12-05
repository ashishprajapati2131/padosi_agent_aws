"""
Admin Panel Views for WhatsApp Agent Bot & OpenWA Command Center
=================================================================
Provides comprehensive management, analytics, session lifecycle controls,
real-time OpenWA connection status, QR code display, and audit logs.
"""

import json
import logging
import os
import re
from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse
from django.views.decorators.http import require_POST, require_GET
from django.core.paginator import Paginator
from django.db.models import Sum, Count, Q
from django.utils import timezone
from django.contrib import messages

from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.admin_panel.models import AdminActivityLog
from apps.home.models.site_setting import SiteSetting
from apps.wa_agent_bot.models import WaBotSession, WaBotMessageLog
from apps.wa_agent_bot.services.openwa_admin_service import (
    get_openwa_session_status,
    get_openwa_qr_code,
    control_openwa_session,
    send_admin_test_whatsapp,
    get_openwa_config,
    sync_openwa_webhook,
    run_pipeline_test,
    list_openwa_sessions,
)
from apps.agents.models import AgentSubscription
from apps.wa_agent_bot.services import flow_switches, liafi_flow, mdrt2027, webhook_trace
from apps.agents.models import PaymentStatus

logger = logging.getLogger(__name__)


def _log_admin_action(request, action, target_type, target_id, details=""):
    try:
        AdminActivityLog.log(
            action, target_type, target_id, details=details, request=request
        )
    except Exception as e:
        logger.warning(f"AdminActivityLog failed: {e}")


def wa_bot_dashboard(request):
    """
    Main WhatsApp & OpenWA Command Center.
    Displays live server connection health, QR code scanner, key analytics,
    conversion funnel, and fast action controls.
    """
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")

    # 1. Fetch live OpenWA status
    openwa_status = get_openwa_session_status()
    qr_data = None
    # OpenWA status names vary by version, so try for a QR whenever the server is up but not paired.
    if openwa_status.get("online") and not openwa_status.get("is_connected"):
        qr_resp = get_openwa_qr_code()
        if qr_resp.get("success"):
            qr_data = qr_resp.get("qr_code")

    # 2. Master Bot Status
    # Same reading as the webhook: the setting is stored as the text "True"/"False".
    from apps.wa_agent_bot.views import is_wa_bot_enabled

    bot_enabled = is_wa_bot_enabled()
    from apps.wa_agent_bot.services.notification_service import (
        lead_alerts_enabled,
        view_alert_settings,
    )

    # 3. Overall Statistics & Funnel
    total_sessions = WaBotSession.objects.count()
    registered_sessions = WaBotSession.objects.filter(is_registered=True).count()
    awaiting_payment = WaBotSession.objects.filter(
        state=WaBotSession.STATE_AWAITING_PAYMENT
    ).count()
    in_progress = total_sessions - registered_sessions

    # Conversion rate
    conversion_rate = (
        round((registered_sessions / total_sessions * 100), 1)
        if total_sessions > 0
        else 0
    )

    # Total Revenue generated via bot subscriptions
    bot_agents = WaBotSession.objects.filter(agent__isnull=False).values_list(
        "agent_id", flat=True
    )
    revenue_agg = AgentSubscription.objects.filter(
        agent_id__in=bot_agents, payment_status=PaymentStatus.COMPLETED
    ).aggregate(total_rev=Sum("registration_amount"))
    total_revenue = revenue_agg["total_rev"] or 0

    # Message Counts
    now = timezone.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today = Q(created_at__gte=today_start)
    msg_counts = WaBotMessageLog.objects.aggregate(
        total=Count("id"),
        today=Count("id", filter=today),
        today_in=Count("id", filter=today & Q(direction=WaBotMessageLog.DIRECTION_IN)),
        today_out=Count(
            "id", filter=today & Q(direction=WaBotMessageLog.DIRECTION_OUT)
        ),
    )
    total_msgs, today_msgs = msg_counts["total"], msg_counts["today"]
    today_in, today_out = msg_counts["today_in"], msg_counts["today_out"]

    # Step-by-Step Funnel
    state_counts = dict(
        WaBotSession.objects.values("state")
        .annotate(count=Count("id"))
        .values_list("state", "count")
    )
    funnel = [
        {
            "step": "1. Welcome & Intro",
            "key": "welcome",
            "count": state_counts.get("welcome", 0),
        },
        {
            "step": "2. Basic Info (Name/Mobile/Email)",
            "key": "info",
            "count": (
                state_counts.get("ask_fullname", 0)
                + state_counts.get("ask_email", 0)
                + state_counts.get("ask_mobile", 0)
            ),
        },
        {
            "step": "3. Location & Exp (State/Pincode)",
            "key": "loc",
            "count": (
                state_counts.get("ask_state", 0)
                + state_counts.get("ask_pincode", 0)
                + state_counts.get("ask_experience", 0)
            ),
        },
        {
            "step": "4. Segments & Review",
            "key": "segments",
            "count": (
                state_counts.get("ask_segments", 0) + state_counts.get("confirm", 0)
            ),
        },
        {
            "step": "5. Plan Selection & Payment",
            "key": "payment",
            "count": (
                state_counts.get("ask_plan", 0)
                + state_counts.get("awaiting_payment", 0)
            ),
        },
        {
            "step": "6. Registered & Active",
            "key": "logged_in",
            "count": (state_counts.get("logged_in", 0) + registered_sessions),
        },
    ]

    # Recent 6 Sessions
    recent_sessions = WaBotSession.objects.select_related("agent").order_by(
        "-last_message_at"
    )[:6]

    # Recent 8 Logs
    recent_logs = WaBotMessageLog.objects.select_related("session").order_by(
        "-created_at"
    )[:8]
    liafi_analytics = liafi_flow.analytics()

    context = {
        "openwa_status": openwa_status,
        "qr_data": qr_data,
        "bot_enabled": bot_enabled,
        "lead_alerts_enabled": lead_alerts_enabled(),
        "view_alerts": view_alert_settings(),
        "stats": {
            "total_sessions": total_sessions,
            "registered": registered_sessions,
            "awaiting_payment": awaiting_payment,
            "in_progress": in_progress,
            "conversion_rate": conversion_rate,
            "total_revenue": total_revenue,
            "total_msgs": total_msgs,
            "today_msgs": today_msgs,
            "today_in": today_in,
            "today_out": today_out,
        },
        "funnel": funnel,
        "recent_sessions": recent_sessions,
        "recent_logs": recent_logs,
        "openwa_config": get_openwa_config(),
        "current_webhook_url": request.build_absolute_uri("/wa-bot/webhook/"),
        "flows": flow_switches.all_switches(),
        "diag": {
            "bot_on": bot_enabled,
            "secret_set": bool(os.environ.get("WA_BOT_WEBHOOK_SECRET", "").strip()),
            "openwa_connected": bool(openwa_status.get("online") and openwa_status.get("is_connected")),
            "openwa_status": openwa_status.get("status") or "unknown",
            "bot_phone": openwa_status.get("phone"),
            "liafi_on": flow_switches.is_on(flow_switches.LIAFI),
            "last_seen": webhook_trace.last_seen(),
            "events": webhook_trace.recent()[:15],
        },
        "liafi": liafi_flow.get_settings(),
        "liafi_stats": liafi_flow.stats(),
        "liafi_analytics": liafi_analytics,
        "liafi_costing": liafi_flow.costing(liafi_analytics),
    }
    return render(request, "admin/whatsapp/dashboard.html", context)


@require_POST
def wa_bot_save_liafi(request):
    """Save the LIAFI event panel: sales/support numbers, app link, reminders."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"success": False, "error": "Invalid request"}, status=400)

    app_link = str(data.get("app_link", "")).strip()
    contact_image = str(data.get("contact_image", "")).strip()
    if any(link and not link.startswith("https://") for link in (app_link, contact_image)):
        return JsonResponse({"success": False, "error": "Links must start with https://"})
    numbers = {}
    for field in ("sales_number", "support_number"):
        value = str(data.get(field, "")).strip()
        if value and not re.fullmatch(r"\+?[\d\s-]{8,20}", value):
            return JsonResponse({"success": False, "error": "Enter phone numbers like +91 98765 43210"})
        numbers[field] = value
    start_words = None
    if "start_keywords" in data:
        from apps.wa_agent_bot.models import BotFlow
        from apps.wa_agent_bot.services.state_machine import (
            BACK_KEYWORDS, CANCEL_KEYWORDS, REGISTER_KEYWORDS, RESTART_KEYWORDS,
        )

        start_words = [re.sub(r"\s+", " ", w).strip().lower() for w in str(data.get("start_keywords", "")).split(",")]
        start_words = list(dict.fromkeys(w for w in start_words if w))
        if not start_words:
            return JsonResponse({"success": False, "error": "Keep at least one start keyword (e.g. liafi)."})
        if any(len(w) > 30 or not re.fullmatch(r"[a-z0-9 ]+", w) for w in start_words):
            return JsonResponse({"success": False, "error": "Start keywords: letters, numbers and spaces only, up to 30 each."})
        # The bot's own commands would stop working for new chats.
        bot_words = set(REGISTER_KEYWORDS) | set(CANCEL_KEYWORDS) | set(BACK_KEYWORDS) | set(RESTART_KEYWORDS)
        clash = sorted(set(start_words) & bot_words)
        if clash:
            return JsonResponse({"success": False, "error": f"{', '.join(clash)}: already a bot command."})
        flow_words = {w: f.name for f in BotFlow.objects.filter(is_active=True) for w in f.keyword_list()}
        clash = sorted(w for w in start_words if w in flow_words)
        if clash:
            return JsonResponse({"success": False,
                                 "error": f"{clash[0]}: already starts the Bot Flow \"{flow_words[clash[0]]}\"."})
    form_flow_id = str(data.get("form_flow_id", "")).strip()
    if form_flow_id and not form_flow_id.isdigit():
        return JsonResponse({"success": False, "error": "The form (Flow) ID is a number from WhatsApp Manager"})

    SiteSetting.set_value(liafi_flow.SETTING_APP_LINK, app_link, group="whatsapp")
    if "form_flow_id" in data:
        SiteSetting.set_value(liafi_flow.SETTING_FORM_FLOW_ID, form_flow_id, group="whatsapp")
    if start_words is not None:
        SiteSetting.set_value(liafi_flow.SETTING_START_KEYWORDS, ", ".join(start_words), group="whatsapp")
    if "contact_image" in data:
        SiteSetting.set_value(liafi_flow.SETTING_CONTACT_IMAGE, contact_image, group="whatsapp")
    SiteSetting.set_value(liafi_flow.SETTING_SALES, numbers["sales_number"], group="whatsapp")
    SiteSetting.set_value(liafi_flow.SETTING_SUPPORT, numbers["support_number"], group="whatsapp")
    if "reminder_hours" in data:
        try:
            hours = int(data.get("reminder_hours"))
        except (TypeError, ValueError):
            return JsonResponse({"success": False, "error": "Reminder hours must be a whole number"})
        if not 1 <= hours <= 72:
            return JsonResponse({"success": False, "error": "Reminder hours must be between 1 and 72"})
        SiteSetting.set_value(liafi_flow.SETTING_REMINDER_HOURS, hours, group="whatsapp")
        SiteSetting.set_value(liafi_flow.SETTING_REMINDER_ON, data.get("reminder_enabled") is True, group="whatsapp")

    _log_admin_action(request, "update_liafi_settings", "System", 0, "LIAFI links/numbers")
    return JsonResponse({"success": True})


@require_POST
def wa_bot_save_liafi_costs(request):
    """Save the WhatsApp / Razorpay rates the LIAFI cost card uses."""
    if not _get_admin_from_session(request):
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)
    try:
        data = json.loads(request.body or b"{}")
        values = {key: float(data[key]) for key, _, _ in liafi_flow.COST_SETTINGS}
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"success": False, "error": "Enter a number in every rate field"}, status=400)
    if any(v < 0 or v > 100000 for v in values.values()):
        return JsonResponse({"success": False, "error": "Rates must be between 0 and 100000"})
    for key, value in values.items():
        SiteSetting.set_value(key, value, group="whatsapp")
    _log_admin_action(request, "update_liafi_costs", "System", 0, "LIAFI cost rates")
    return JsonResponse({"success": True})


def wa_bot_lic_branches(request):
    """LIC branch list: search it, upload a CSV / Excel file (update + add), download a sample."""
    from django.core.paginator import Paginator
    from django.http import HttpResponse

    from apps.wa_agent_bot.models import LicBranch
    from apps.wa_agent_bot.services import lic_branches

    if not _get_admin_from_session(request):
        return redirect("admin_login")
    if request.GET.get("sample"):
        response = HttpResponse(lic_branches.sample_csv(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="lic_branches_sample.csv"'
        return response
    if request.method == "POST":
        upload = request.FILES.get("branch_file")
        if not upload:
            messages.error(request, "Choose a .csv or .xlsx file.")
        elif upload.size > 10 * 1024 * 1024:
            messages.error(request, "The file must be under 10 MB.")
        else:
            try:
                result = lic_branches.import_file(upload)
            except ValueError as e:
                messages.error(request, str(e))
            except Exception:
                logger.exception("LIC branch upload failed")
                messages.error(request, "Could not read that file. Save it as .xlsx or .csv and try again.")
            else:
                note = (f"{result['added']} added, {result['updated']} updated, {result['unchanged']} unchanged, "
                        f"{len(result['skipped'])} skipped.")
                _log_admin_action(request, "upload_lic_branches", "System", 0, note)
                messages.success(request, "LIC branches uploaded: " + note)
                for reason in result["skipped"][:10]:
                    messages.warning(request, "Skipped " + reason)
        return redirect("admin_wa_lic_branches")

    query = (request.GET.get("q") or "").strip()[:60]
    branches = LicBranch.objects.all()
    if query:
        code = lic_branches.normalize_code(query)
        branches = branches.filter(Q(code=code) | Q(name__icontains=query) | Q(division__icontains=query)
                                   | Q(zone__icontains=query))
    page = Paginator(branches, 50).get_page(request.GET.get("page"))
    return render(request, "admin/whatsapp/lic_branches.html",
                  {"page": page, "query": query, "total": LicBranch.objects.count()})


WELCOME_IMAGE_MAX = 5 * 1024 * 1024  # WhatsApp's limit for an image


@require_POST
def wa_bot_liafi_welcome_image(request):
    """Upload (JPEG/PNG, real file type checked) or remove the picture on the LIAFI first message."""
    from django.urls import reverse

    if not _get_admin_from_session(request):
        return redirect("admin_login")
    back = redirect(reverse("admin_wa_dashboard") + "#liafiPanel")
    old_url = liafi_flow._setting(liafi_flow.SETTING_WELCOME_IMAGE)
    if request.POST.get("remove"):
        SiteSetting.set_value(liafi_flow.SETTING_WELCOME_IMAGE, "", group="whatsapp")
        _delete_welcome_file(old_url)
        _log_admin_action(request, "remove_liafi_welcome_image", "System", 0, "")
        messages.success(request, "Welcome picture removed: the first LIAFI message is text only.")
        return back

    try:
        url = save_bot_picture(request.FILES.get("welcome_image"), "welcome")
    except ValueError as e:
        messages.error(request, str(e))
        return back
    SiteSetting.set_value(liafi_flow.SETTING_WELCOME_IMAGE, url, group="whatsapp")
    _delete_welcome_file(old_url)
    _log_admin_action(request, "set_liafi_welcome_image", "System", 0, url[:200])
    messages.success(request, "Welcome picture saved: it now shows on the first LIAFI message.")
    if not _public_image_reachable(url):
        messages.warning(
            request,
            f"The picture did not open as an image at {url}. WhatsApp drops the whole first message "
            "(text too) when it cannot fetch the picture: check the link opens from outside, or remove the picture.",
        )
    return back


def save_bot_picture(upload, prefix):
    """Validate (real JPEG/PNG, under 5 MB) and store a picture the bot sends; returns its absolute URL.
    Stored under wa_bot/liafi/ so _delete_welcome_file can remove it when replaced."""
    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    from apps.agents.utils.file_validation import _decode_image, detect_binary_kind
    from apps.wa_agent_bot.services.site_url import bot_site_url

    data = upload.read(WELCOME_IMAGE_MAX + 1) if upload else b""
    kind = detect_binary_kind(data)
    if kind not in ("jpeg", "png") or _decode_image(data) != kind:  # full decode: a PNG header alone is not a picture
        raise ValueError("Choose a JPG or PNG picture (WhatsApp accepts only these).")
    if len(data) > WELCOME_IMAGE_MAX:
        raise ValueError("The picture must be under 5 MB.")
    path = default_storage.save(f"wa_bot/liafi/{prefix}_{timezone.now():%Y%m%d%H%M%S}.{'jpg' if kind == 'jpeg' else 'png'}",
                                ContentFile(data))
    return bot_site_url() + default_storage.url(path)  # absolute: WhatsApp fetches it


def _delete_welcome_file(url):
    """Drop a replaced/removed welcome picture from storage (only our own wa_bot/liafi/ uploads)."""
    from urllib.parse import unquote, urlsplit

    from django.conf import settings
    from django.core.files.storage import default_storage

    path = unquote(urlsplit(url or "").path)
    media = urlsplit(settings.MEDIA_URL).path
    name = path[len(media):] if path.startswith(media) else ""
    if not name.startswith("wa_bot/liafi/") or ".." in name:
        return
    try:
        default_storage.delete(name)
    except Exception as e:
        logger.warning(f"Could not delete old LIAFI welcome picture {name}: {e}")


def _public_image_reachable(url):
    """Best effort: the public link answers with an image, as WhatsApp's fetcher will need."""
    import requests

    try:
        res = requests.head(url, timeout=5, allow_redirects=True)
    except requests.RequestException:
        return False
    return res.status_code == 200 and res.headers.get("Content-Type", "").startswith("image/")


@require_POST
def wa_bot_liafi_create_form(request):
    """Create + publish the LIAFI registration form on the official WhatsApp number."""
    if not _get_admin_from_session(request):
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)
    ok, message = liafi_flow.create_registration_form()
    if ok:
        _log_admin_action(request, "create_liafi_form", "System", 0, message[:200])
    return JsonResponse({"success": ok, "message": message, "error": "" if ok else message})


@require_POST
def wa_bot_toggle_flow(request):
    """Switch one bot flow (registration, LIAFI, LIAFI event mode) on or off."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"success": False, "error": "Invalid request"}, status=400)

    key = str(data.get("key", ""))
    enabled = data.get("enabled") is True
    if not flow_switches.set_switch(key, enabled):
        return JsonResponse({"success": False, "error": "Unknown flow"}, status=400)

    _log_admin_action(request, "toggle_wa_flow", "System", 0, f"{key}={enabled}")
    return JsonResponse({"success": True, "key": key, "enabled": enabled})


def wa_bot_sessions_list(request):
    """List of all WhatsApp bot agent sessions with search, filters, and actions."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")

    search_query = request.GET.get("q", "").strip()
    state_filter = request.GET.get("state", "").strip()

    sessions_qs = (
        WaBotSession.objects.select_related("agent").all().order_by("-last_message_at")
    )

    if search_query:
        sessions_qs = sessions_qs.filter(
            Q(phone_number__icontains=search_query)
            | Q(agent__fullname__icontains=search_query)
            | Q(agent__email__icontains=search_query)
        )

    if state_filter:
        sessions_qs = sessions_qs.filter(state=state_filter)

    total_sessions = WaBotSession.objects.count()
    registered_count = WaBotSession.objects.filter(is_registered=True).count()
    awaiting_count = WaBotSession.objects.filter(
        state=WaBotSession.STATE_AWAITING_PAYMENT
    ).count()
    in_progress = total_sessions - registered_count

    paginator = Paginator(sessions_qs, 25)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "page_obj": page_obj,
        "search_query": search_query,
        "state_filter": state_filter,
        "stats": {
            "total": total_sessions,
            "registered": registered_count,
            "awaiting_payment": awaiting_count,
            "in_progress": in_progress,
        },
        "bot_enabled": SiteSetting.get_value("wa_agent_bot_enabled", True),
    }
    return render(request, "admin/whatsapp/sessions.html", context)


def wa_bot_logs_list(request):
    """Audit trail of incoming and outgoing WhatsApp messages."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")

    phone_filter = "".join(c for c in request.GET.get("phone", "") if c.isdigit())
    dir_filter = request.GET.get("direction", "").strip()
    status_filter = request.GET.get("status", "").strip()
    category_filter = request.GET.get("category", "").strip()
    search_query = request.GET.get("q", "").strip()

    # The list reads phone_number off the log row, so no join to sessions is needed.
    logs_qs = WaBotMessageLog.objects.order_by("-created_at")

    if phone_filter:
        logs_qs = logs_qs.filter(phone_number__contains=phone_filter)
    if dir_filter:
        logs_qs = logs_qs.filter(direction=dir_filter)
    if status_filter:
        logs_qs = logs_qs.filter(status=status_filter)
    if category_filter:
        logs_qs = logs_qs.filter(category=category_filter)
    if search_query:
        logs_qs = logs_qs.filter(content__icontains=search_query)

    # One aggregate query instead of a COUNT per stat card.
    stats = WaBotMessageLog.objects.aggregate(
        total=Count("id"),
        incoming=Count("id", filter=Q(direction=WaBotMessageLog.DIRECTION_IN)),
        outgoing=Count(
            "id",
            filter=Q(
                direction=WaBotMessageLog.DIRECTION_OUT,
                status=WaBotMessageLog.STATUS_SENT,
            ),
        ),
        failed=Count("id", filter=Q(status=WaBotMessageLog.STATUS_FAILED)),
        lead_alerts=Count("id", filter=Q(category="lead_alert")),
    )

    paginator = Paginator(logs_qs, 50)
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    context = {
        "page_obj": page_obj,
        "phone_filter": phone_filter,
        "dir_filter": dir_filter,
        "status_filter": status_filter,
        "category_filter": category_filter,
        "category_choices": WaBotMessageLog.CATEGORY_CHOICES,
        "search_query": search_query,
        "stats": stats,
        "bot_enabled": SiteSetting.get_value("wa_agent_bot_enabled", True),
    }
    return render(request, "admin/whatsapp/logs.html", context)


def wa_bot_security_status(request):
    """
    Security & Anti-Abuse Dashboard for WhatsApp & OpenWA.
    Displays Webhook verification, Rate limiting, Razorpay Secret validation,
    and Active API key security checklist.
    """
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")

    from apps.agents.services.razorpay_checkout import (
        razorpay_credentials,
        razorpay_webhook_secret,
    )

    openwa_cfg = get_openwa_config()
    webhook_secret = os.environ.get("WA_BOT_WEBHOOK_SECRET", "")
    rzp_secret = razorpay_webhook_secret()
    rzp_key, _ = razorpay_credentials()

    security_checks = [
        {
            "title": "Razorpay Webhook Signature Verification",
            "status": "SECURE" if bool(rzp_secret) else "WARNING",
            "desc": "Verifies HMAC-SHA256 signature on payment_link.paid events"
            if rzp_secret
            else "Webhook secret not set in .env (development mode active)",
            "icon": "fa-solid fa-shield-check text-success"
            if rzp_secret
            else "fa-solid fa-triangle-exclamation text-warning",
        },
        {
            "title": "OpenWA Webhook HMAC Auth",
            "status": "ACTIVE" if bool(webhook_secret) else "INFO",
            "desc": "Inbound messages verified via X-Webhook-Signature"
            if webhook_secret
            else "Optional secret not configured; OpenWA sends to secure internal port",
            "icon": "fa-solid fa-lock text-success"
            if webhook_secret
            else "fa-solid fa-info-circle text-info",
        },
        {
            "title": "Rate Limiter & Anti-Flood Protection",
            "status": "ACTIVE",
            "desc": "Maximum 10 messages per minute per phone number via Django Cache",
            "icon": "fa-solid fa-gauge-high text-success",
        },
        {
            "title": "Plain-Text Password Suppression",
            "status": "ENFORCED",
            "desc": "Passwords are never exposed in plaintext on public web pages; dispatched exclusively via private WhatsApp & Email",
            "icon": "fa-solid fa-eye-slash text-success",
        },
        {
            "title": "OpenWA API Key Authorization",
            "status": "AUTHENTICATED"
            if bool(openwa_cfg.get("api_key"))
            else "UNSECURED",
            "desc": "Outbound REST API protected with Operator X-API-Key"
            if openwa_cfg.get("api_key")
            else "No API Key configured on OpenWA server",
            "icon": "fa-solid fa-key text-success"
            if openwa_cfg.get("api_key")
            else "fa-solid fa-triangle-exclamation text-danger",
        },
        {
            "title": "Payment Spoofing Guard",
            "status": "ENFORCED",
            "desc": "Payment callbacks require verified captured status via Razorpay API before subscription activation",
            "icon": "fa-solid fa-fingerprint text-success",
        },
    ]

    context = {
        "security_checks": security_checks,
        "bot_enabled": SiteSetting.get_value("wa_agent_bot_enabled", True),
        "openwa_cfg": openwa_cfg,
    }
    return render(request, "admin/whatsapp/security.html", context)


# ── Action Endpoints (AJAX / POST) ──────────────────────────────────────────


@require_POST
def wa_bot_toggle_service(request):
    """Toggle the master bot on/off."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    current = SiteSetting.get_value("wa_agent_bot_enabled", True)
    if isinstance(current, str):
        current = current.lower() in ("true", "1", "yes")

    new_val = not bool(current)
    SiteSetting.set_value("wa_agent_bot_enabled", new_val)

    _log_admin_action(
        request, "toggle_wa_bot", "System", 0, f"Bot enabled set to {new_val}"
    )
    return JsonResponse({"success": True, "enabled": new_val})


@require_POST
def wa_bot_toggle_lead_alerts(request):
    """Feature flag: WhatsApp agents when they receive a new lead."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from apps.wa_agent_bot.services.notification_service import (
        LEAD_ALERT_SETTING,
        lead_alerts_enabled,
    )

    new_val = not lead_alerts_enabled()
    SiteSetting.set_value(LEAD_ALERT_SETTING, new_val)

    _log_admin_action(
        request,
        "toggle_wa_lead_alerts",
        "System",
        0,
        f"Lead WhatsApp alerts set to {new_val}",
    )
    return JsonResponse({"success": True, "enabled": new_val})


@require_POST
def wa_bot_save_view_alerts(request):
    """Card-view / profile-view WhatsApp alerts: on/off switches and how many top cards get the card alert."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    from apps.wa_agent_bot.services.notification_service import (
        MAX_VIEW_ALERT_TOP_N,
        VIEW_ALERTS_SETTING,
    )

    try:
        data = json.loads(request.body or b"{}")
        top_n = int(data.get("top_n", 3))
    except (ValueError, TypeError):
        return JsonResponse(
            {"success": False, "error": "Top cards must be a number"}, status=400
        )
    if not 1 <= top_n <= MAX_VIEW_ALERT_TOP_N:
        return JsonResponse(
            {
                "success": False,
                "error": f"Top cards must be 1 to {MAX_VIEW_ALERT_TOP_N}",
            },
            status=400,
        )

    conf = {
        "card_enabled": bool(data.get("card_enabled")),
        "profile_enabled": bool(data.get("profile_enabled")),
        "top_n": top_n,
    }
    SiteSetting.set_value(VIEW_ALERTS_SETTING, conf)
    _log_admin_action(
        request,
        "save_wa_view_alerts",
        "System",
        0,
        f"View WhatsApp alerts set to {conf}",
    )
    return JsonResponse({"success": True, **conf})


@require_POST
def wa_bot_session_action(request):
    """Trigger lifecycle actions on OpenWA session (start, stop, restart, logout)."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    action = request.POST.get("action", "").strip().lower()
    success, msg = control_openwa_session(action)

    _log_admin_action(request, f"openwa_{action}", "OpenWA_Session", 0, msg)
    return JsonResponse({"success": success, "message": msg})


@require_GET
def wa_bot_get_qr_ajax(request):
    """Return fresh live QR code for AJAX polling."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    res = get_openwa_qr_code()
    status_res = get_openwa_session_status()
    return JsonResponse(
        {
            "success": res.get("success", False),
            "qr_code": res.get("qr_code", ""),
            "status": status_res.get("status", "unknown"),
            "is_connected": status_res.get("is_connected", False),
            "is_qr_ready": status_res.get("is_qr_ready", False),
            "phone": status_res.get("phone"),
            "error": status_res.get("error") or res.get("error"),
        }
    )


@require_POST
def wa_bot_send_test_message(request):
    """Send an administrator test message via OpenWA."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    phone = request.POST.get("phone", "").strip()
    text = request.POST.get("text", "").strip()

    if not phone or not text:
        return JsonResponse(
            {"success": False, "error": "Phone number and message text are required"}
        )

    success, msg = send_admin_test_whatsapp(phone, text)
    _log_admin_action(
        request, "send_wa_test_message", "WhatsAppMessage", 0, f"To: {phone} — {msg}"
    )
    return JsonResponse({"success": success, "message": msg})


@require_POST
def wa_bot_reset_session(request, session_id):
    """Reset a specific agent's onboarding session back to welcome state."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    session = get_object_or_404(WaBotSession, pk=session_id)
    session.state = WaBotSession.STATE_WELCOME
    session.registration_data = {}
    session.session_context = {}
    session.save()

    _log_admin_action(
        request,
        "reset_wa_session",
        "WaBotSession",
        session.pk,
        f"Reset phone {session.phone_number}",
    )
    return JsonResponse(
        {
            "success": True,
            "message": f"Session for {session.phone_number} reset to Welcome state",
        }
    )


@require_POST
def wa_bot_resend_credentials(request, session_id):
    """Resend credentials to both WhatsApp and Email for a registered agent."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    session = get_object_or_404(WaBotSession, pk=session_id)
    agent = session.agent
    if not agent:
        return JsonResponse(
            {"success": False, "error": "No Agent record linked to this session"}
        )

    # Resend only. Calling the payment activation here marked unpaid checkouts as
    # completed (free paid plan) and sent nothing for already-paid ones.
    sub = (
        AgentSubscription.objects.filter(
            agent=agent, payment_status=PaymentStatus.COMPLETED
        )
        .order_by("-id")
        .first()
    )
    if not sub:
        return JsonResponse(
            {
                "success": False,
                "error": "No paid subscription for this agent; credentials are sent after payment.",
            }
        )

    reg_data = (
        session.registration_data if isinstance(session.registration_data, dict) else {}
    )
    password = session.generated_password or reg_data.get("temp_password")
    if not password:
        return JsonResponse(
            {
                "success": False,
                "error": "No stored temporary password. Ask the agent to use Forgot Password.",
            }
        )

    from apps.agents.services.brevo import email_service
    from apps.wa_agent_bot.services.message_sender import send_text_message
    from apps.wa_agent_bot.services.message_templates import render as render_template
    from apps.wa_agent_bot.services.site_url import bot_site_url

    welcome_msg = render_template(
        "welcome",
        agent_name=agent.fullname,
        login_url=f"{bot_site_url()}/agent-login/",
        email=agent.email,
        password=password,
        plan=sub.selected_plan,
    )
    wa_ok = bool(
        send_text_message(
            session.phone_number, welcome_msg, category="welcome", session=session
        ).get("success")
    )
    try:
        email_ok = bool(agent.email) and email_service.send_welcome(
            agent.email, agent.fullname, password, sub.selected_plan
        )
    except Exception:
        logger.exception("Resend credentials email failed for agent %s", agent.id)
        email_ok = False

    _log_admin_action(
        request,
        "resend_wa_credentials",
        "Agent",
        agent.id,
        f"Resent credentials: WhatsApp {session.phone_number}={'ok' if wa_ok else 'failed'}, "
        f"email {agent.email}={'ok' if email_ok else 'failed'}",
    )
    if not (wa_ok or email_ok):
        return JsonResponse(
            {
                "success": False,
                "error": "Sending failed on both WhatsApp and Email. Check the WhatsApp server and Brevo settings.",
            }
        )
    return JsonResponse(
        {
            "success": True,
            "message": f"WhatsApp: {'sent' if wa_ok else 'FAILED'} ({session.phone_number}) · Email: {'sent' if email_ok else 'FAILED'} ({agent.email})",
        }
    )


@require_POST
def wa_bot_save_config(request):
    """Save OpenWA Server URL, Session ID, and API Key to SiteSetting."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    base_url = request.POST.get("base_url", "").strip()
    session_id = request.POST.get("session_id", "").strip()
    api_key = request.POST.get("api_key", "").strip()

    if not base_url or not session_id:
        return JsonResponse(
            {"success": False, "error": "OpenWA Server URL and Session ID are required"}
        )

    SiteSetting.set_value("wa_bot_openwa_base_url", base_url)
    SiteSetting.set_value("wa_bot_openwa_session_id", session_id)
    if api_key:
        SiteSetting.set_value("wa_bot_openwa_api_key", api_key)

    # Immediately test connection
    status = get_openwa_session_status()
    is_online = status.get("online", False)
    msg = f"Configuration saved! Remote server is {'ONLINE' if is_online else 'OFFLINE / UNREACHABLE'}"

    _log_admin_action(
        request,
        "update_openwa_config",
        "System",
        0,
        f"URL: {base_url}, Session: {session_id}",
    )
    return JsonResponse(
        {
            "success": True,
            "message": msg,
            "online": is_online,
            "latency_ms": status.get("latency_ms", 0),
            "session_status": status.get("status", "unknown"),
        }
    )


@require_POST
def wa_bot_sync_webhook(request):
    """Automatically register or update the webhook on the remote OpenWA server."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    webhook_url = request.POST.get("webhook_url", "").strip()
    if not webhook_url:
        webhook_url = request.build_absolute_uri("/wa-bot/webhook/")

    success, message, _ = sync_openwa_webhook(webhook_url)
    _log_admin_action(
        request,
        "sync_openwa_webhook",
        "OpenWA_Webhook",
        0,
        f"Webhook: {webhook_url} — {message}",
    )
    return JsonResponse(
        {"success": success, "message": message, "webhook_url": webhook_url}
    )


@require_POST
def wa_bot_pipeline_test(request):
    """Check and repair every link WhatsApp → OpenWA → this server, and report the broken one."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    result = run_pipeline_test(request.build_absolute_uri("/wa-bot/webhook/"))
    _log_admin_action(
        request, "wa_pipeline_test", "OpenWA_Webhook", 0, f"ok={result['ok']} — {result['verdict'][:150]}"
    )
    return JsonResponse({"success": True, **result})


@require_GET
def wa_bot_list_remote_sessions(request):
    """Fetch all sessions configured on the OpenWA server to auto-populate the UI."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)

    base_url = request.GET.get("base_url", "").strip() or None
    api_key = request.GET.get("api_key", "").strip() or None

    success, sessions, err = list_openwa_sessions(
        override_base_url=base_url, override_api_key=api_key
    )
    return JsonResponse(
        {
            "success": success,
            "sessions": sessions,
            "error": err,
        }
    )


def wa_bot_liafi_flow(request):
    """The LIAFI conversation drawn step by step, each step with its current message and an Edit link."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")
    from apps.wa_agent_bot.services import message_templates as mt

    overrides = mt.get_overrides()
    has_form = bool(liafi_flow.get_settings()["form_flow_id"])
    menu = "Text + list (4 options)"

    def msg(key, note="", kind="Text", same_as=""):
        """kind: how it reaches the agent; same_as: sent inside that message, so it costs nothing extra."""
        name = "liafi_" + key
        return {
            "key": name,
            "label": mt.TEMPLATES[name]["label"].replace("LIAFI · ", ""),
            "text": overrides.get(name) or mt.TEMPLATES[name]["default"],
            "customized": bool(overrides.get(name)),
            "note": note,
            "kind": kind,
            "same_as": same_as,
        }

    steps = [
        {"title": "Start", "icon": "fa-play",
         "note": "Agent sends LIAFI to the bot number (or any message while Event mode is ON).",
         "settings": ("Bot flows switches", "#botFlows"), "messages": []},
        {"title": "Welcome", "icon": "fa-hand", "note": "Buttons: Register Now → registration · Change Language → language list · Mission MDRT 2027 → its link",
         "messages": [msg("welcome", kind="Text + 3 buttons"),
                      msg("mdrt", "Sent when the agent taps Mission MDRT 2027.", "Text with link"),
                      msg("contacts", "Sent for Contact Us: the button on reminders and option 3 of the profile "
                                      "menu.", "Text + buttons")],
         "settings": ("Sales / Support numbers", "#liafiPanel")},
        {"title": "Name" + (" (registration form)" if has_form else ""), "icon": "fa-user",
         "note": "Language chosen in option 2 applies from here on (8 languages)." + (
             " The intro goes out with a Fill details button: name, email and branch code in one form."
             " Email and branch code below are asked only when an answer is wrong." if has_form else ""),
         "messages": [msg("regIntro", kind="Text + form button" if has_form else "Text"),
                      msg("askName", "Fallback text if the form cannot be sent." if has_form else "",
                          same_as="Registration intro")]},
        {"title": "Email", "icon": "fa-envelope",
         "messages": [msg("askEmail"), msg("emailRetry", "When the email looks wrong."),
                      msg("emailTaken", "When the email already has an account.")]},
        {"title": "LIC branch code", "icon": "fa-building",
         "note": "The code is looked up in Admin → WhatsApp → LIC branches; a code not in the list is still accepted.",
         "messages": [msg("askBranch")], "settings": ("LIC branch list", "#liafiPanel")},
        {"title": "Profile reserved", "icon": "fa-id-card",
         "note": "Agent account + Razorpay link are created (highest plan) and sent in one message with the menu:"
                 " 1 Activate (link again) · 2 App · 3 Contact · 4 Change plan",
         "messages": [msg("profile", kind=menu), msg("activate", "Inside the profile-reserved message, and again for option 1.", menu),
                      msg("app", "Option 2.", menu),
                      msg("branchInfo", "Added to the profile-reserved message when the agent's code is in the "
                                        "LIC branch list.", same_as="Profile reserved")],
         "settings": ("App link", "#liafiPanel")},
        {"title": "After payment", "icon": "fa-circle-check",
         "note": "Sent together with the login details once Razorpay confirms the payment.",
         "messages": [msg("activatedIntro"), msg("activatedApp", same_as="Activated: opening"),
                      msg("activatedShare", same_as="Activated: opening"),
                      msg("activatedOutro", same_as="Activated: opening")]},
        {"title": "Reminder (stopped part-way)", "icon": "fa-bell",
         "note": "Sent once per step after the hours set in the LIAFI panel, then the same question again.",
         "messages": [msg("reminderIntro")], "settings": ("Reminder on/off and hours", "#liafiPanel")},
    ]
    return render(request, "admin/whatsapp/liafi_flow.html", {"steps": steps, "price": liafi_flow.message_prices()})


def wa_bot_messages(request):
    """Edit WhatsApp notification templates and keyword auto-replies."""
    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")

    from apps.wa_agent_bot.services import message_templates as mt

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save_language":
            from apps.home.services.message_languages import normalize_lang

            lang = normalize_lang(request.POST.get("language"))
            SiteSetting.set_value(mt.LANGUAGE_SETTING, lang, group="whatsapp")
            _log_admin_action(request, "wa_save_language", "WhatsAppTemplate", 0, lang)
            messages.success(request, "Bot message language saved.")
            return redirect("admin_wa_messages")
        if action in ("save_template", "reset_template"):
            key = request.POST.get("key", "")
            if key not in mt.TEMPLATES:
                messages.error(request, "Unknown template.")
                return redirect("admin_wa_messages")
            overrides = dict(mt.get_overrides())
            i18n = dict(mt.get_translations())
            if action == "reset_template":
                overrides.pop(key, None)
                i18n.pop(key, None)
                messages.success(
                    request,
                    f"'{mt.TEMPLATES[key]['label']}' reset to the default text.",
                )
            else:
                text = request.POST.get("text", "").replace("\r\n", "\n").strip()
                errors = (
                    mt.template_errors(key, text)
                    if text
                    else ["Message cannot be empty."]
                )
                if errors:
                    for err in errors:
                        messages.error(request, err)
                    return redirect(f"{request.path}#tpl-{key}")
                from apps.home.services.message_languages import (
                    LANGUAGES,
                    clean_translations,
                )

                names = {c: n for c, n, _ in LANGUAGES}
                good, bad = {}, []
                for code, tr in clean_translations(
                    request.POST.get("text_i18n"), mt.MAX_TEMPLATE_LEN
                ).items():
                    if mt.template_errors(key, tr):
                        bad.append(names.get(code, code))
                    else:
                        good[code] = tr
                if bad:
                    messages.error(
                        request,
                        "Not saved. These translations have wrong or broken {placeholders}: "
                        + ", ".join(bad)
                        + ". Fix them or press Translate again.",
                    )
                    return redirect(f"{request.path}#tpl-{key}")
                overrides[key] = text
                if good:
                    i18n[key] = good
                else:
                    i18n.pop(key, None)
                messages.success(request, f"'{mt.TEMPLATES[key]['label']}' saved.")
            SiteSetting.set_value(mt.TEMPLATES_SETTING, overrides, group="whatsapp")
            SiteSetting.set_value(mt.I18N_SETTING, i18n, group="whatsapp")
            _log_admin_action(request, f"wa_{action}", "WhatsAppTemplate", 0, key)
            return redirect(f"{request.path}#tpl-{key}")

        if action == "save_keywords":
            rules, seen = [], set()
            for keyword, reply, match, active in zip(
                request.POST.getlist("keyword"),
                request.POST.getlist("reply"),
                request.POST.getlist("match"),
                request.POST.getlist("active"),
            ):
                keyword, reply = (
                    keyword.strip()[:100],
                    reply.replace("\r\n", "\n").strip()[: mt.MAX_TEMPLATE_LEN],
                )
                if not keyword and not reply:
                    continue  # blank row
                if not keyword or not reply:
                    messages.error(
                        request,
                        f"Each keyword needs both a keyword and a reply ('{keyword or reply[:30]}').",
                    )
                    return redirect(f"{request.path}#keywords")
                if keyword.lower() in seen:
                    messages.error(request, f"Keyword '{keyword}' is listed twice.")
                    return redirect(f"{request.path}#keywords")
                seen.add(keyword.lower())
                rules.append(
                    {
                        "keyword": keyword,
                        "reply": reply,
                        "match": "contains" if match == "contains" else "exact",
                        "active": active == "1",
                    }
                )
            if len(rules) > mt.MAX_KEYWORDS:
                messages.error(
                    request, f"At most {mt.MAX_KEYWORDS} keywords are allowed."
                )
                return redirect(f"{request.path}#keywords")
            SiteSetting.set_value(mt.KEYWORDS_SETTING, rules, group="whatsapp")
            _log_admin_action(
                request,
                "wa_save_keywords",
                "WhatsAppKeyword",
                0,
                f"{len(rules)} keyword(s)",
            )
            messages.success(
                request,
                f"{len(rules)} keyword auto-repl{'y' if len(rules) == 1 else 'ies'} saved.",
            )
            return redirect(f"{request.path}#keywords")

        messages.error(request, "Unknown action.")
        return redirect("admin_wa_messages")

    overrides = mt.get_overrides()
    i18n = mt.get_translations()
    templates = [
        {
            "key": key,
            "label": spec["label"],
            "placeholders": spec["placeholders"],
            "text": overrides.get(key) or spec["default"],
            "customized": key in overrides,
            "i18n": i18n.get(key) or {},
            "image_slot": key in mdrt2027.REPLY_IMAGE_SETTINGS,
            "image": SiteSetting.get_value(mdrt2027.REPLY_IMAGE_SETTINGS[key], "") if key in mdrt2027.REPLY_IMAGE_SETTINGS else "",
        }
        for key, spec in mt.TEMPLATES.items()
    ]
    return render(
        request,
        "admin/whatsapp/messages.html",
        {
            "templates": templates,
            "keywords": mt.get_keyword_replies(),
            "max_len": mt.MAX_TEMPLATE_LEN,
            "bot_language": mt.get_language(),
            "price": liafi_flow.message_prices(),
        },
    )


MAX_BROADCAST_LEN = 4000


def _int_in(value, lo, hi, default):
    try:
        return min(hi, max(lo, int(float(value))))
    except (TypeError, ValueError):
        return default


def _float_in(value, lo, hi, default):
    try:
        return min(hi, max(lo, float(value)))
    except (TypeError, ValueError):
        return default


def _broadcast_rows(qs):
    from apps.wa_agent_bot.services import broadcast

    rows = []
    for b in qs:
        b.c = broadcast.counts(b)
        rows.append(b)
    return rows


def _agents_with_place(qs):
    """Attach plan/state/city labels for the broadcast filters; one pincode query for all agents."""
    from apps.agents.services.agent_city import _city_from_pincode_row
    from apps.home.models.pincode import Pincode
    from apps.wa_agent_bot.services.broadcast import card_image_url, profile_link

    agents = list(qs)
    pins = {a.agent_pincode for a in agents if a.agent_pincode}
    rows = (
        {r.pincode: r for r in Pincode.objects.filter(pincode__in=pins)} if pins else {}
    )
    for a in agents:
        row = rows.get(a.agent_pincode)
        profile = getattr(a, "profile", None) if hasattr(a, "profile") else None
        state = (
            ((profile.state if profile else "") or (row.state if row else "") or "")
            .strip()
            .title()
        )
        a.plan_label = (a.plan_type or "").strip().title() or "No plan"
        a.state_label = (
            state
            if state and state.lower() not in ("other", "na", "n/a", "none")
            else "Unknown"
        )
        a.city_label = _city_from_pincode_row(row) or "Unknown"
        a.profile_url = profile_link(a)
        a.card_url = card_image_url(a)
    return agents


def wa_bot_broadcast(request):
    """Save a WhatsApp broadcast to selected active agents and/or an uploaded sheet; the background job sends it."""
    from django.core.validators import validate_email
    from django.core.exceptions import ValidationError
    from apps.admin_panel.models.admin_auth import Admin
    from apps.agents.models import Agent
    from apps.wa_agent_bot.models import WaBroadcast
    from apps.wa_agent_bot.services import broadcast

    admin_id = _get_admin_from_session(request)
    if not admin_id:
        return redirect("admin_login")

    if request.method == "POST":
        message = request.POST.get("message", "").strip()
        add_link = request.POST.get("add_link") == "1"
        send_card = request.POST.get("send_card") == "1"
        ids = [int(i) for i in request.POST.getlist("agent_ids") if str(i).isdigit()]
        paldi_all = request.POST.get("paldi_all") == "1"
        upload = request.FILES.get("sheet")
        rate_count = _int_in(request.POST.get("rate_count"), 1, 1000, 49)
        rate_hours = _float_in(request.POST.get("rate_hours"), 0.1, 168, 4)
        min_gap = _int_in(request.POST.get("min_gap_seconds"), 5, 3600, 60)
        alert_email = request.POST.get("alert_email", "").strip()

        if not message or len(message) > MAX_BROADCAST_LEN:
            messages.error(
                request, f"Write a message (up to {MAX_BROADCAST_LEN} characters)."
            )
            return redirect("admin_wa_broadcast")
        if alert_email:
            try:
                validate_email(alert_email)
            except ValidationError:
                messages.error(request, "Alert email is not a valid email address.")
                return redirect("admin_wa_broadcast")
        sheet_rows = []
        if upload:
            try:
                sheet_rows = broadcast.parse_sheet(upload)
            except ValueError as e:
                messages.error(request, f"Sheet: {e}")
                return redirect("admin_wa_broadcast")
            if not sheet_rows:
                messages.error(
                    request, "Sheet: no valid 10-digit mobile numbers found."
                )
                return redirect("admin_wa_broadcast")

        who = Q(status="active", id__in=ids)
        if paldi_all:
            # Every Paldi participant, whatever their status.
            who |= Q(event_referral_participant__isnull=False)
        agents = Agent.objects.filter(who).select_related("profile", "event_referral_participant").order_by("id")
        recipients = broadcast.build_recipients(
            agents=agents, sheet_rows=sheet_rows, add_link=add_link
        )
        if not recipients:
            messages.error(request, "Select at least one agent or upload a sheet.")
            return redirect("admin_wa_broadcast")

        b = broadcast.create_broadcast(
            recipients,
            message,
            add_link=add_link,
            send_card=send_card,
            rate_count=rate_count,
            rate_hours=rate_hours,
            min_gap_seconds=min_gap,
            alert_email=alert_email,
            created_by=request.session.get("admin_name", ""),
        )
        _log_admin_action(
            request,
            "wa_broadcast_created",
            "WaBroadcast",
            b.pk,
            f"{len(recipients)} recipients ({len(ids)} agents selected{', all Paldi agents' if paldi_all else ''}, "
            f"{len(sheet_rows)} sheet rows), "
            f"{rate_count} msgs / {rate_hours} h, min gap {min_gap}s: {message[:200]}",
        )
        messages.success(
            request,
            f"Broadcast #{b.pk} saved for {len(recipients)} numbers. It sends in the background: "
            f"about one message every {round(b.gap_seconds / 60, 1)} min.",
        )
        return redirect("admin_wa_broadcast")

    active = [WaBroadcast.STATUS_RUNNING, WaBroadcast.STATUS_BLOCKED]
    agents = _agents_with_place(
        Agent.objects.filter(status="active")
        .select_related("profile")
        .order_by("fullname")
    )
    paldi_sample = (
        Agent.objects.filter(event_referral_participant__isnull=False)
        .select_related("profile")
        .order_by("id")
        .first()
    )
    paldi_sample_data = None
    if paldi_sample:
        paldi_sample_data = {
            "name": paldi_sample.fullname,
            "link": broadcast.profile_link(paldi_sample),
            "card": broadcast.card_image_url(paldi_sample),
        }
    return render(
        request,
        "admin/whatsapp/broadcast.html",
        {
            "agents": agents,
            "filter_plans": sorted({a.plan_label for a in agents}),
            "filter_states": sorted({a.state_label for a in agents}),
            "filter_cities": sorted({a.city_label for a in agents}),
            "active_broadcasts": _broadcast_rows(
                WaBroadcast.objects.filter(status__in=active).order_by("id")
            ),
            "past_broadcasts": _broadcast_rows(
                WaBroadcast.objects.exclude(status__in=active).order_by("-id")[:10]
            ),
            "admin_email": Admin.objects.filter(pk=admin_id)
            .values_list("email", flat=True)
            .first()
            or "",
            "max_len": MAX_BROADCAST_LEN,
            "paldi_count": Agent.objects.filter(
                event_referral_participant__isnull=False
            ).count(),
            "paldi_sample_data": paldi_sample_data,
            "max_rows": broadcast.MAX_SHEET_ROWS,
            "templates": broadcast.get_templates(),
            "sender": broadcast.sender_status(),
        },
    )


@require_POST
def wa_bot_broadcast_action(request, broadcast_id):
    from apps.wa_agent_bot.services import broadcast

    if not _get_admin_from_session(request):
        return redirect("admin_login")
    action = request.POST.get("action")
    if action == "cancel" and broadcast.cancel_broadcast(broadcast_id):
        messages.info(
            request,
            f"Broadcast #{broadcast_id} stopped. Messages already sent stay sent.",
        )
    elif action == "resume" and broadcast.resume_now(broadcast_id):
        messages.info(
            request,
            f"Broadcast #{broadcast_id} will try sending again within a minute.",
        )
    else:
        messages.error(request, "That broadcast cannot be changed now.")
        return redirect("admin_wa_broadcast")
    _log_admin_action(request, f"wa_broadcast_{action}", "WaBroadcast", broadcast_id)
    return redirect("admin_wa_broadcast")


@require_POST
def wa_bot_broadcast_progress(request):
    """Polled every 10 s by the open Broadcast page: sends any due message, then returns progress."""
    from apps.wa_agent_bot.models import WaBroadcast
    from apps.wa_agent_bot.services import broadcast

    if not _get_admin_from_session(request):
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)
    try:
        broadcast.process_broadcasts(max_seconds=1, source="page")
    except Exception:
        logger.exception("[WA-Broadcast] sending from the page failed")
    rows = _broadcast_rows(
        WaBroadcast.objects.filter(
            status__in=[WaBroadcast.STATUS_RUNNING, WaBroadcast.STATUS_BLOCKED]
        ).order_by("id")
    )
    return JsonResponse(
        {
            "success": True,
            "sender": broadcast.sender_status(),
            "broadcasts": [
                {
                    "id": b.pk,
                    "status": b.status,
                    "last_error": b.last_error,
                    "next_send_at": b.next_send_at.strftime("%d %b %H:%M:%S")
                    if b.next_send_at
                    else "",
                    **b.c,
                }
                for b in rows
            ],
        }
    )


@require_POST
def wa_bot_broadcast_templates(request):
    """Save or delete a pre-drafted broadcast message (AJAX)."""
    from apps.wa_agent_bot.services import broadcast

    if not _get_admin_from_session(request):
        return JsonResponse({"success": False, "error": "Unauthorized"}, status=401)
    op, name = request.POST.get("op"), request.POST.get("name", "")
    try:
        if op == "save":
            items = broadcast.save_template(
                name,
                request.POST.get("text", ""),
                MAX_BROADCAST_LEN,
                request.POST.get("text_i18n"),
            )
        elif op == "delete":
            items = broadcast.delete_template(name)
        else:
            return JsonResponse(
                {"success": False, "error": "Unknown action"}, status=400
            )
    except ValueError as e:
        return JsonResponse({"success": False, "error": str(e)})
    _log_admin_action(
        request, f"wa_broadcast_template_{op}", "WaBroadcastTemplate", 0, name[:60]
    )
    return JsonResponse({"success": True, "templates": items})
