"""Public Mission MDRT 2027 planner (/LIC/MissionMDRT2027) and its tracking endpoint."""

import json
import logging

from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_POST

from apps.admin_panel.middleware.security import ThreatMonitorMiddleware
from apps.home.views.leads import _rate_limited
from apps.wa_agent_bot.models import MdrtJourney, WaBotSession
from apps.wa_agent_bot.services import mdrt2027

logger = logging.getLogger(__name__)

# New journeys per IP per hour; far below the event limit, since each one is a new row (one
# visitor makes one). shortcut: a stall on shared venue Wi-Fi shares one IP, raise it if visitors get 429s.
NEW_JOURNEYS_PER_IP_HOUR = 60


def _wa_session(ref):
    sid = mdrt2027.session_id_from(ref)
    return WaBotSession.objects.filter(pk=sid).first() if sid else None


@never_cache  # a ?r= link renders the WhatsApp user's name, email and mobile
@ensure_csrf_cookie
def mission_page(request):
    cfg = mdrt2027.get_config()
    if not cfg["enabled"]:
        raise Http404("Mission MDRT 2027 is closed")
    ref = request.GET.get("r", "")[:80]
    prefill = {"name": "", "email": "", "mobile": "", "branch": ""}
    session = _wa_session(ref)
    if session:
        data = session.registration_data or {}
        prefill = {
            "name": str(data.get("name") or "")[:120],
            "email": str(data.get("email") or "")[:190],
            "mobile": "".join(c for c in session.phone_number if c.isdigit())[-10:],
            "branch": str((data.get("liafi") or {}).get("branch_code") or "")[:30],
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
        **mdrt2027.script_data(),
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
        branch = str(data.get("branch", "")).strip().upper()
        lang = str(data["lang"]).strip() if "lang" in data else None
        errors = mdrt2027.contact_errors(name, mobile, email, branch, lang)
        if errors:
            return JsonResponse({"ok": False, "errors": errors}, status=400)
        data = {**data, "name": name, "mobile": mobile, "email": email, "branch": branch, "lang": lang or ""}

    journey = MdrtJourney.objects.filter(token=token).first()
    if journey is None:
        if _rate_limited(f"mdrt2027:new:{ip}", NEW_JOURNEYS_PER_IP_HOUR, 3600):
            return JsonResponse({"ok": False, "error": "Too many requests"}, status=429)
        session = _wa_session(str(body.get("r", ""))[:80])
        try:
            with transaction.atomic():
                journey = MdrtJourney.objects.create(
                    token=token,
                    wa_session=session,
                    source="whatsapp" if session else str(body.get("src", ""))[:40] or "direct",
                    mobile="".join(c for c in session.phone_number if c.isdigit())[-10:] if session else "",
                    ip=ip[:45],
                    user_agent=request.META.get("HTTP_USER_AGENT", "")[:255],
                )
        except IntegrityError:  # the page's first events arrive together; another request created it
            journey = MdrtJourney.objects.get(token=token)
    try:
        mdrt2027.record(journey, str(body.get("step", "")), action, data)
    except Exception:
        logger.exception("MDRT 2027 tracking failed")
        return JsonResponse({"ok": False}, status=500)
    # The page puts this code in the WhatsApp request; the bot links the sender's number by it.
    return JsonResponse({"ok": True, "ref": mdrt2027.ref_code(journey)} if action == "submit" else {"ok": True})


def mission_report(request):
    """The visitor's 1-page summary PDF. Only for a journey that submitted its details (token is the secret)."""
    import io

    from django.http import HttpResponse
    from django.template.loader import render_to_string

    from apps.agents.services.invoice import get_logo_data_uri, link_callback

    token = request.GET.get("t", "")
    ip = ThreatMonitorMiddleware.get_client_ip(request) or ""
    if not mdrt2027.TOKEN_RE.match(token) or _rate_limited(f"mdrt2027:pdf:{ip}", 30, 3600):
        raise Http404
    journey = MdrtJourney.objects.filter(token=token).exclude(submitted_at=None).first()
    if journey is None:
        raise Http404
    html = render_to_string("pdf/mdrt2027_report.html", {
        **mdrt2027.report_context(journey),
        "logo_src": get_logo_data_uri(),
    })
    from xhtml2pdf import pisa  # imported here: heavy, only PDFs need it

    out = io.BytesIO()
    if pisa.CreatePDF(html, dest=out, link_callback=link_callback, encoding="utf-8").err:
        logger.error("MDRT 2027 report PDF failed for journey %s", journey.pk)
        raise Http404
    mdrt2027.record(journey, "done", "report_download", {})
    response = HttpResponse(out.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="Mission-MDRT-2027-report.pdf"'
    response["Cache-Control"] = "no-store"
    return response
