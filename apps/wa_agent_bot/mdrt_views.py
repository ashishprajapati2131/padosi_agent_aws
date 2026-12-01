"""Public Mission MDRT 2027 planner (/LIC/MissionMDRT2027) and its tracking endpoint."""

import json
import logging

from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from apps.admin_panel.middleware.security import ThreatMonitorMiddleware
from apps.home.views.leads import _rate_limited
from apps.wa_agent_bot.models import MdrtJourney, WaBotSession
from apps.wa_agent_bot.services import mdrt2027

logger = logging.getLogger(__name__)


def _wa_session(ref):
    sid = mdrt2027.session_id_from(ref)
    return WaBotSession.objects.filter(pk=sid).first() if sid else None


@ensure_csrf_cookie
def mission_page(request):
    cfg = mdrt2027.get_config()
    if not cfg["enabled"]:
        raise Http404("Mission MDRT 2027 is closed")
    ref = request.GET.get("r", "")[:80]
    prefill = {"name": "", "email": "", "mobile": ""}
    session = _wa_session(ref)
    if session:
        data = session.registration_data or {}
        prefill = {
            "name": str(data.get("name") or "")[:120],
            "email": str(data.get("email") or "")[:190],
            "mobile": "".join(c for c in session.phone_number if c.isdigit())[-10:],
        }
    page = {
        "plans": [
            {k: p[k] for k in ("key", "name", "price", "dm", "ai", "at", "bo", "by")}
            for p in cfg["plans"]
        ],
        "ref": ref if session else "",
        "src": "whatsapp" if session else request.GET.get("utm_source", "")[:40],
        "prefill": prefill,
        "callback": "".join(c for c in mdrt2027.callback_number() if c.isdigit()),
        "stall": cfg["stall"],
        "logo": static("img/logo-400.webp"),
    }
    return render(request, "public/mission_mdrt_2027.html", {"page": page})


@require_POST
def mission_track(request):
    """One page event: {t: token, step, action, data}. Creates the journey on its first event."""
    ip = ThreatMonitorMiddleware.get_client_ip(request) or ""
    if _rate_limited(f"mdrt2027:ip:{ip}", 600, 3600):
        return JsonResponse({"ok": False, "error": "Too many requests"}, status=429)
    try:
        body = json.loads(request.body[:8000] or b"{}")
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)
    if not isinstance(body, dict):
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)
    token = str(body.get("t", ""))
    if not mdrt2027.TOKEN_RE.match(token):
        return JsonResponse({"ok": False, "error": "Bad token"}, status=400)
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    action = str(body.get("action", ""))[:40] or "view"

    if action == "submit":
        name = str(data.get("name", "")).strip()
        mobile = "".join(c for c in str(data.get("mobile", "")) if c.isdigit())[-10:]
        email = str(data.get("email", "")).strip()
        errors = mdrt2027.contact_errors(name, mobile, email)
        if errors:
            return JsonResponse({"ok": False, "errors": errors}, status=400)
        data = {**data, "name": name, "mobile": mobile, "email": email}

    journey = MdrtJourney.objects.filter(token=token).first()
    if journey is None:
        session = _wa_session(str(body.get("r", ""))[:80])
        journey = MdrtJourney(
            token=token,
            wa_session=session,
            source="whatsapp" if session else str(body.get("src", ""))[:40] or "direct",
            ip=ip[:45],
            user_agent=request.META.get("HTTP_USER_AGENT", "")[:255],
        )
        if session:
            journey.mobile = "".join(c for c in session.phone_number if c.isdigit())[
                -10:
            ]
    try:
        mdrt2027.record(journey, str(body.get("step", "")), action, data)
    except Exception:
        logger.exception("MDRT 2027 tracking failed")
        return JsonResponse({"ok": False}, status=500)
    # The stall pass shows MDRT-<id>; staff find the visitor by it in admin.
    return JsonResponse({"ok": True, "code": journey.pk} if action == "submit" else {"ok": True})
