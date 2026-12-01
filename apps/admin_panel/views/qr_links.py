"""Dynamic QR links: print the QR once, change its link / pre-filled text any time from the admin panel."""

import logging
from urllib.parse import urlsplit

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db.models import F, Sum
from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.models.qr_link import QrLink
from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.wa_agent_bot.services.site_url import bot_site_url

logger = logging.getLogger(__name__)

_HTTPS_URL = URLValidator(schemes=["https"])
# Link-preview fetchers (WhatsApp, Facebook, Slack...) open the link without anyone scanning it.
_PREVIEW_AGENTS = ("bot", "facebookexternalhit", "whatsapp", "preview")


def _log(request, action, link):
    try:
        AdminActivityLog.log(
            action,
            "QrLink",
            link.id,
            details=f"{link.title} -> {link.target_url}"[:200],
            request=request,
        )
    except Exception as e:
        logger.warning(f"AdminActivityLog failed: {e}")


def _clean(request):
    """Validated (title, target_url, pre_text) from the POST, or (None, error message)."""
    title = request.POST.get("title", "").strip()[:120]
    target_url = request.POST.get("target_url", "").strip()
    pre_text = request.POST.get("pre_text", "").strip()[:1000]
    if not title:
        return None, "Give the QR a name."
    if not _is_https_url(target_url):
        return None, "Link must be a full https:// web address."
    return (title, target_url, pre_text), None


def _is_https_url(url):
    """https only, with a real host: blocks javascript:/data:/http and junk behind a public redirect."""
    if len(url) > 1000 or any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        _HTTPS_URL(url)
    except ValidationError:
        return False
    return bool(urlsplit(url).netloc)


def qr_links_index(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    links = list(QrLink.objects.all())
    for link in links:  # fixed public origin: the printed QR must not depend on the Host the admin used
        link.qr_url = bot_site_url() + reverse("qr_link_open", args=[link.code])
    return render(
        request,
        "admin/qr_links/index.html",
        {
            "links": links,
            "total_scans": QrLink.objects.aggregate(t=Sum("scan_count"))["t"] or 0,
        },
    )


@require_POST
def qr_links_save(request):
    """Create (no id) or update (id) a QR link. Updating keeps the code, so printed QRs keep working."""
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    data, error = _clean(request)
    if error:
        messages.error(request, error)
        return redirect("admin_qr_links_index")
    title, target_url, pre_text = data
    link_id = request.POST.get("id", "").strip()
    if link_id:
        if not link_id.isdigit():
            raise Http404("No such QR link.")
        link = get_object_or_404(QrLink, id=link_id)
        link.title, link.target_url, link.pre_text = title, target_url, pre_text
        link.save()
        _log(request, "update_qr_link", link)
        messages.success(
            request, f"“{title}” updated. The same QR now opens the new link."
        )
    else:
        link = QrLink.objects.create(
            title=title, target_url=target_url, pre_text=pre_text
        )
        _log(request, "create_qr_link", link)
        messages.success(request, f"QR “{title}” created. Download and print it.")
        return redirect(reverse("admin_qr_links_index") + f"?new={link.code}")  # page opens its QR
    return redirect("admin_qr_links_index")


@require_POST
def qr_links_toggle(request, id):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    link = get_object_or_404(QrLink, id=id)
    link.is_active = not link.is_active
    link.save(update_fields=["is_active", "updated_at"])
    _log(request, "toggle_qr_link", link)
    messages.success(
        request, f"“{link.title}” is now {'ON' if link.is_active else 'OFF'}."
    )
    return redirect("admin_qr_links_index")


@require_POST
def qr_links_delete(request, id):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    link = get_object_or_404(QrLink, id=id)
    _log(request, "delete_qr_link", link)
    link.delete()
    messages.success(
        request, "QR link deleted. Printed copies of it will stop working."
    )
    return redirect("admin_qr_links_index")


def qr_link_open(request, code):
    """Public: where a scanned QR lands. 302 + no-store so a changed link takes effect immediately."""
    link = QrLink.objects.filter(code=code, is_active=True).first()
    if not link:
        raise Http404("This QR code is not active.")
    agent = request.META.get("HTTP_USER_AGENT", "").lower()
    if request.method == "GET" and not any(bot in agent for bot in _PREVIEW_AGENTS):
        QrLink.objects.filter(id=link.id).update(scan_count=F("scan_count") + 1)
    response = HttpResponseRedirect(link.destination)
    response["Cache-Control"] = "no-store"
    return response
