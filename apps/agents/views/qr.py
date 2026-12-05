"""Agent QR preview/download and public card landing."""

import logging
import re

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from apps.agents.services.qr_branded import get_or_create_qr_png
from apps.agents.services.review_growth import (
    QR_TYPE_LABELS,
    QR_TYPES,
    is_qr_enabled,
    qr_access_for_plan,
)
from apps.agents.views.dashboard import _resolve_agent_plan

logger = logging.getLogger(__name__)


def _ensure_profile(agent, preferred_slug=None):
    """Ensure agent has a valid AgentProfile with a usable slug and active card visibility."""
    if not agent:
        return None
    from apps.agents.models import AgentProfile
    from django.utils.text import slugify

    profile = agent.get_primary_profile()
    if not profile:
        candidate_slug = (
            preferred_slug
            or slugify(agent.fullname)
            or slugify((agent.email or "").split("@")[0])
            or str(agent.id)
        )
        unique_slug = candidate_slug
        count = 1
        while (
            AgentProfile.objects.filter(slug=unique_slug).exclude(agent=agent).exists()
        ):
            unique_slug = f"{candidate_slug}-{count}"
            count += 1

        profile, _ = AgentProfile.objects.get_or_create(
            agent=agent,
            defaults={
                "slug": unique_slug,
                "display_name": agent.fullname or "Agent",
                "is_card_visible": True,
                "is_profile_visible": True,
            },
        )
    else:
        # If profile exists but slug is empty
        if not profile.slug:
            candidate_slug = (
                preferred_slug
                or slugify(agent.fullname)
                or slugify((agent.email or "").split("@")[0])
                or str(agent.id)
            )
            unique_slug = candidate_slug
            count = 1
            while (
                AgentProfile.objects.filter(slug=unique_slug)
                .exclude(agent=agent)
                .exists()
            ):
                unique_slug = f"{candidate_slug}-{count}"
                count += 1
            profile.slug = unique_slug
            try:
                profile.save(update_fields=["slug", "updated_at"])
            except Exception:
                pass

        # Ensure is_card_visible has a valid boolean value
        if getattr(profile, "is_card_visible", None) is None:
            profile.is_card_visible = True
            try:
                profile.save(update_fields=["is_card_visible", "updated_at"])
            except Exception:
                pass

    return agent


def _resolve_agent_by_slug(slug):
    """Resolve a public /card/<slug>/ to an Agent. Read-only: never creates profiles.

    1. Profile slug (case-insensitive)
    2. Numeric agent ID
    3. Slugified fullname / display_name, only when exactly one agent matches
       (keeps old name-based links working without guessing between namesakes)
    """
    if not slug:
        return None

    import urllib.parse
    from django.utils.text import slugify
    from django.db.models import Q
    from apps.agents.models import Agent

    raw_slug = str(slug).strip()
    unquoted = urllib.parse.unquote(raw_slug).strip()
    normalized_slug = slugify(unquoted) or raw_slug.lower()
    with_spaces = unquoted.replace("-", " ").replace("_", " ").strip()

    agent = Agent.objects.filter(
        Q(profile__slug__iexact=raw_slug)
        | Q(profile__slug__iexact=unquoted)
        | Q(profile__slug__iexact=normalized_slug)
    ).first()
    if agent:
        return agent

    if raw_slug.isdigit():
        agent = Agent.objects.filter(id=int(raw_slug)).first()
        if agent:
            return agent

    if not normalized_slug:
        return None
    matches = set()
    for candidate in Agent.objects.filter(
        Q(fullname__iexact=unquoted)
        | Q(fullname__iexact=with_spaces)
        | Q(profile__display_name__iexact=unquoted)
        | Q(profile__display_name__iexact=with_spaces)
    ).distinct()[:5]:
        profile = candidate.get_primary_profile()
        names = (candidate.fullname, getattr(profile, "display_name", None))
        if any(slugify(n or "") == normalized_slug for n in names):
            matches.add(candidate.pk)
    if len(matches) == 1:
        return Agent.objects.filter(pk=matches.pop()).first()
    return None


_PUBLIC_HIDDEN_STATUSES = (
    "incomplete",
    "pending_payment",
    "suspended",
    "deleted",
    "inactive",
    "blacklisted",
)


def _hidden_from_public(agent):
    """Unpaid, blocked, or fully restricted agents get no public card, QR or leads."""
    from apps.agents.services.account_auth import agent_account_is_active
    if not agent_account_is_active(agent):
        return True
    return agent.status in _PUBLIC_HIDDEN_STATUSES or bool(
        getattr(agent, "is_blacklisted", False)
    )


def _liafi_profile_preview(agent):
    """A LIAFI event signup may show its profile page before paying (the WhatsApp "Preview Your Profile"
    link). Only the page and its link-preview image (og-image): card downloads, QR and lead capture
    stay behind _hidden_from_public."""
    from apps.agents.services.account_auth import agent_account_is_active

    draft = agent.registration_draft if isinstance(agent.registration_draft, dict) else {}
    return (
        agent.status == "pending_payment"
        and "liafi" in draft
        and agent_account_is_active(agent)
        and not getattr(agent, "is_blacklisted", False)
    )


def _card_viewer_is_privileged(request, agent):
    """Owner of the card or a logged-in admin.

    A restricted account stays hidden from its owner. Only an admin preview
    may still open it.
    """
    from apps.agents.services.account_auth import (
        agent_account_is_active,
        request_is_admin_preview,
    )
    if not agent_account_is_active(agent):
        return request_is_admin_preview(request)
    logged_agent = _logged_in_agent(request)
    is_owner = bool(logged_agent and logged_agent.id == agent.id)
    if not is_owner and request.user.is_authenticated:
        is_owner = bool(
            getattr(request.user, "agent", None) == agent
            or getattr(agent, "user", None) == request.user
        )
    if is_owner:
        return True
    try:
        from apps.admin_panel.auth import _get_admin_from_session
        return bool(_get_admin_from_session(request))
    except Exception:
        return False


_CARD_UNLOCK_SESSION_KEY = "card_phone_unlocked"


def _card_phone_digits(value):
    digits = re.sub(r"[^0-9]", "", str(value or ""))
    if len(digits) > 10:
        digits = digits[-10:]
    return digits if len(digits) == 10 else ""


def _card_call_digits(agent, profile):
    return _card_phone_digits(getattr(agent, "mobile", "")) or _card_phone_digits(
        getattr(profile, "whatsapp", "") if profile else ""
    )


def _card_whatsapp_digits(agent, profile):
    return _card_phone_digits(
        getattr(profile, "whatsapp", "") if profile else ""
    ) or _card_phone_digits(getattr(agent, "mobile", ""))


def _mark_card_phone_unlocked(request, agent_id):
    unlocked = [int(item) for item in (request.session.get(_CARD_UNLOCK_SESSION_KEY) or [])]
    agent_id = int(agent_id)
    if agent_id not in unlocked:
        unlocked.append(agent_id)
    request.session[_CARD_UNLOCK_SESSION_KEY] = unlocked[-20:]
    request.session.modified = True


def _card_phone_unlocked(request, agent):
    if _card_viewer_is_privileged(request, agent):
        return True
    unlocked = request.session.get(_CARD_UNLOCK_SESSION_KEY) or []
    return int(agent.id) in {int(item) for item in unlocked}


def _card_contact_url(request, agent, profile, interaction, customer_name):
    """Destination opened only after a lead is stored. Never rendered on the public page."""
    if interaction == "save":
        slug = (
            (getattr(profile, "slug", None) if profile else None)
            or getattr(agent, "agent_slug", None)
            or str(agent.id)
        )
        return reverse("agents:agent_card_vcf", kwargs={"slug": slug})

    if interaction == "call":
        digits = _card_call_digits(agent, profile)
        return f"tel:+91{digits}" if digits else ""

    digits = _card_whatsapp_digits(agent, profile)
    if not digits:
        return ""
    import urllib.parse

    agent_name = (
        (getattr(profile, "display_name", "") if profile else "")
        or getattr(agent, "fullname", "")
        or "Advisor"
    ).strip()
    from apps.home.services.message_languages import pick, request_language
    from apps.admin_panel.services.digital_card_studio import (
        get_digital_card_studio_config,
    )

    card_cfg = profile.get_card_config() if profile and hasattr(profile, "get_card_config") else {}
    wa_lang = request_language(request)
    custom = (card_cfg.get("whatsapp_msg") or "").strip()
    if custom:
        custom = pick(custom, card_cfg.get("whatsapp_msg_i18n"), wa_lang)
    else:
        studio_cfg = get_digital_card_studio_config()
        custom = (
            studio_cfg.get("default_whatsapp_msg")
            or "Hello {agent_name}, I saw your visiting card on PadosiAgent."
        )
        custom = pick(custom, studio_cfg.get("default_whatsapp_msg_i18n"), wa_lang)
        custom = pick(custom, card_cfg.get("whatsapp_msg_i18n"), wa_lang)
    message = (custom or "").replace("{agent_name}", agent_name)
    if customer_name and customer_name not in message:
        message += f"\n\nRegards,\n{customer_name}"
    return (
        "https://api.whatsapp.com/send/?phone=91"
        + digits
        + "&text="
        + urllib.parse.quote(message)
        + "&type=phone_number&app_absent=0"
    )


def _safe_card_link(url):
    """Allow only http(s), relative, tel: and mailto: links (browsers ignore tabs/newlines in schemes)."""
    url = (url or "").strip()
    probe = re.sub(r"[\x00-\x20\x7f]+", "", url).lower()
    return (
        url if probe.startswith(("http://", "https://", "/", "tel:", "mailto:")) else ""
    )


def _logged_in_agent(request):
    from apps.agents.services.account_auth import resolve_agent_for_user

    return resolve_agent_for_user(request.user)


def _png_response(png_bytes, filename, download=False):
    response = HttpResponse(png_bytes, content_type="image/png")
    disposition = "attachment" if download else "inline"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", filename).strip("-") or "qr.png"
    response["Content-Disposition"] = f'{disposition}; filename="{safe_name}"'
    response["Cache-Control"] = (
        "public, max-age=3600" if not download else "private, no-store"
    )
    return response


@login_required(login_url="agents:agent_login")
@require_GET
def agent_qr_image(request, qr_type):
    if qr_type not in QR_TYPES or not is_qr_enabled():
        raise Http404("QR service is not available")
    agent = _logged_in_agent(request)
    if not agent:
        raise Http404("Agent not found")
    plan = _resolve_agent_plan(agent.plan_type, agent=agent)
    if not qr_access_for_plan(plan):
        raise Http404("QR service is not available")
    png = get_or_create_qr_png(request, agent, qr_type)
    if not png:
        raise Http404("Could not generate QR code")
    slug = getattr(agent, "agent_slug", None) or str(agent.id)
    return _png_response(png, f"PadosiAgent-{slug}-{qr_type}.png")


@login_required(login_url="agents:agent_login")
@require_GET
def agent_qr_download(request, qr_type):
    if qr_type not in QR_TYPES:
        raise Http404("QR download is not available")
    agent = _logged_in_agent(request)
    if not agent:
        raise Http404("Agent not found")
    plan = _resolve_agent_plan(agent.plan_type, agent=agent)
    if not qr_access_for_plan(plan, download=True):
        raise Http404("QR download is not available")
    png = get_or_create_qr_png(request, agent, qr_type)
    if not png:
        raise Http404("Could not generate QR code")
    try:
        from apps.event_referral.models import TrialAgentActivityLog
        TrialAgentActivityLog.log(
            agent=agent,
            activity_type=TrialAgentActivityLog.ACTIVITY_QR_DOWNLOAD,
            title='QR Code Downloaded',
            description=f'Downloaded {qr_type} QR image',
            details={'qr_type': qr_type},
            request=request,
        )
    except Exception:
        pass
    slug = getattr(agent, "agent_slug", None) or str(agent.id)
    return _png_response(png, f"PadosiAgent-{slug}-{qr_type}.png", download=True)



@require_GET
def public_qr_image(request, slug, qr_type):
    if qr_type not in QR_TYPES or not is_qr_enabled():
        raise Http404("QR service is not available")
    agent = _resolve_agent_by_slug(slug)
    from apps.agents.services.account_auth import public_binary_unavailable_or_404

    if not agent:
        raise Http404("Agent not found")
    if _hidden_from_public(agent) and not _card_viewer_is_privileged(request, agent):
        return public_binary_unavailable_or_404(request, agent)
    plan = _resolve_agent_plan(agent.plan_type, agent=agent)
    if not qr_access_for_plan(plan):
        raise Http404("QR service is not available")
    png = get_or_create_qr_png(request, agent, qr_type)
    if not png:
        raise Http404("Could not generate QR code")
    return _png_response(png, f"PadosiAgent-{slug}-{qr_type}.png")


@require_GET
def public_agent_card(request, slug):
    from django.http import Http404 as _Http404
    from apps.home.models import SiteSetting
    import json
    import urllib.parse

    agent = _resolve_agent_by_slug(slug)
    if not agent:
        raise _Http404("Agent not found")

    # Owner viewing their own card or admin previewing
    is_privileged = _card_viewer_is_privileged(request, agent)
    from apps.agents.services.account_auth import render_public_profile_unavailable

    if not is_privileged and _hidden_from_public(agent):
        return render_public_profile_unavailable(request, agent)
    # Hidden (unpaid/blocked) agents already returned 404 above, so this only fills in a missing
    # profile for a paid agent or the owner/admin, as before.
    _ensure_profile(agent)
    profile = agent.get_primary_profile()
    if profile is None:
        raise _Http404("Agent profile not found")

    # Master Admin ON/OFF Feature Flag
    raw_flag = SiteSetting.get_value("agent_digital_card_enabled", True)
    if raw_flag is None:
        card_feature_enabled = True
    else:
        card_feature_enabled = str(raw_flag).strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )

    if not card_feature_enabled and not is_privileged:
        return render(request, "agents/profile_unavailable.html", status=404)

    is_visible = getattr(profile, "is_card_visible", None)
    if is_visible is None:
        is_visible = getattr(profile, "is_profile_visible", True)
    else:
        is_visible = bool(is_visible)

    if not is_privileged:
        if not is_visible:
            return render(
                request,
                "agents/profile_unavailable.html",
                {
                    "agent": agent,
                    "profile": profile,
                },
                status=404,
            )
        try:
            import time
            sess_key = f"trial_card_view_{agent.id}"
            now_ts = int(time.time())
            last_ts = request.session.get(sess_key, 0)
            if not last_ts or (now_ts - int(last_ts) > 900):
                request.session[sess_key] = now_ts
                from apps.event_referral.models import TrialAgentActivityLog
                referer = (request.META.get('HTTP_REFERER') or '')[:250]
                TrialAgentActivityLog.log(
                    agent=agent,
                    activity_type=TrialAgentActivityLog.ACTIVITY_CARD_VIEW,
                    title='Digital Visiting Card Viewed',
                    description='Visitor viewed digital visiting card',
                    details={'referer': referer},
                    request=request,
                )
        except Exception:
            pass


    agent_plan = _resolve_agent_plan(agent.plan_type, agent=agent)
    display_name = (
        (profile.display_name if profile else "") or agent.fullname or "Agent"
    )
    agent_slug = (
        getattr(profile, "slug", None)
        or getattr(agent, "agent_slug", None)
        or str(slug)
    )

    # Clean phone numbers
    mobile_raw = str(
        getattr(agent, "mobile", "") or getattr(profile, "whatsapp", "") or ""
    ).strip()
    whatsapp_raw = str(
        getattr(profile, "whatsapp", "") or getattr(agent, "mobile", "") or ""
    ).strip()

    mobile_digits = re.sub(r"[^0-9]", "", mobile_raw)
    whatsapp_digits = re.sub(r"[^0-9]", "", whatsapp_raw)
    if len(whatsapp_digits) == 10:
        whatsapp_digits = "91" + whatsapp_digits

    from apps.admin_panel.services.digital_card_studio import (
        get_digital_card_studio_config,
        resolve_effective_section_visibility,
    )

    studio_cfg = get_digital_card_studio_config()
    card_cfg = profile.get_card_config() if profile else {}

    agency_name = (
        card_cfg.get("agency_name") or getattr(profile, "agency_name", "") or ""
    ).strip()
    card_tagline = (
        card_cfg.get("tagline")
        or getattr(profile, "card_tagline", "")
        or studio_cfg.get("default_card_tagline", "")
        or ""
    ).strip()
    card_bio = (
        card_cfg.get("bio")
        or getattr(profile, "career_highlights", "")
        or studio_cfg.get("default_card_bio", "")
        or ""
    ).strip()
    theme_color = (
        card_cfg.get("theme_color") or studio_cfg.get("default_theme_color", "#0B1F3A")
    ).strip()
    if not re.match(r"^#[A-Fa-f0-9]{6}$", theme_color):
        theme_color = studio_cfg.get("default_theme_color", "#0B1F3A")
    theme_color_rgb = f"{int(theme_color[1:3], 16)}, {int(theme_color[3:5], 16)}, {int(theme_color[5:7], 16)}"
    card_banner_css = (
        profile.card_banner_css
        if profile
        else "linear-gradient(135deg, #0B1F3A 0%, #1E3A8A 50%, #0D9488 100%)"
    )

    # Pre-filled WhatsApp message
    from apps.home.services.message_languages import pick, request_language

    wa_lang = request_language(request)
    custom_wa_msg = card_cfg.get("whatsapp_msg")
    if custom_wa_msg:
        custom_wa_msg = pick(custom_wa_msg, card_cfg.get("whatsapp_msg_i18n"), wa_lang)
    else:
        default_tpl = (
            studio_cfg.get("default_whatsapp_msg")
            or "Hello {agent_name},\nI viewed your Digital Visiting Card and would like consultation regarding insurance plans."
        )
        default_tpl = pick(
            default_tpl, studio_cfg.get("default_whatsapp_msg_i18n"), wa_lang
        )
        # Agent translations apply even when the agent left the base text empty.
        default_tpl = pick(default_tpl, card_cfg.get("whatsapp_msg_i18n"), wa_lang)
        custom_wa_msg = default_tpl.replace("{agent_name}", display_name)
    wa_greeting = urllib.parse.quote(custom_wa_msg)
    whatsapp_url = (
        f"https://api.whatsapp.com/send?phone={whatsapp_digits}&text={wa_greeting}"
        if whatsapp_digits
        else ""
    )
    call_url = (
        f"tel:+91{mobile_digits[-10:]}"
        if len(mobile_digits) >= 10
        else (f"tel:{mobile_digits}" if mobile_digits else "")
    )

    # Office address & Google Maps direction link
    office_address = (
        getattr(profile, "office_address", "") or getattr(profile, "address", "") or ""
    ).strip()
    state_name = (
        getattr(profile, "state", None) or getattr(agent, "state", None) or "Gujarat"
    )
    pincode = (
        getattr(agent, "agent_pincode", "") or getattr(profile, "pincode", "") or ""
    )
    maps_query = office_address or f"{state_name} {pincode}".strip()
    google_maps_url = (
        f"https://www.google.com/maps/search/?api=1&query={urllib.parse.quote(maps_query)}"
        if maps_query
        else ""
    )

    # Experience & Profession
    exp_years = profile.experience_years or getattr(agent, "experience_range", "") or ""
    raw_prof = (getattr(agent, "profession", "") or "").strip()
    if raw_prof.lower() in ("lic agent", "lic", "agent", "lic advisor"):
        profession = ""
    else:
        profession = raw_prof

    # Languages
    raw_langs = getattr(profile, "languages", "") or ""
    if isinstance(raw_langs, str):
        languages_list = [l.strip().title() for l in raw_langs.split(",") if l.strip()]
    elif isinstance(raw_langs, (list, tuple)):
        languages_list = [str(l).strip().title() for l in raw_langs if str(l).strip()]
    else:
        languages_list = []

    # Social links parsing (only retain non-empty valid URLs)
    social_links_raw = profile.social_links or {}
    if isinstance(social_links_raw, str):
        try:
            social_links_raw = json.loads(social_links_raw)
        except Exception:
            social_links_raw = {}
    social_links = {}
    for k, v in (social_links_raw or {}).items():
        if (
            v
            and str(v).strip()
            and str(v).strip() != "#"
            and str(v).strip().lower() != "none"
        ):
            social_links[k] = str(v).strip()

    # Specialties / Insurance segments
    specialties = []
    try:
        specialties = list(agent.ordered_insurance_segments or [])
    except Exception:
        specialties = []

    # Rating & Reviews
    try:
        avg_rating = round(float(agent.average_rating or 5.0), 1)
    except Exception:
        avg_rating = 5.0
    try:
        reviews_count = int(
            agent.review_count or agent.reviews.filter(is_approved=True).count()
        )
    except Exception:
        reviews_count = 0

    # Verified Performance Stats
    perf = getattr(agent, "performanceStats", None)
    claims_settled_raw = getattr(perf, "claims_settled", None) if perf else None
    claims_settled_val = None
    if claims_settled_raw is not None:
        try:
            parsed_claims = int(str(claims_settled_raw).strip())
            if parsed_claims > 0:
                claims_settled_val = parsed_claims
        except (ValueError, TypeError):
            claims_settled_val = None

    has_verified_claims = bool(claims_settled_val and claims_settled_val > 0)
    claims_settled = claims_settled_val

    claims_rate_raw = getattr(perf, "success_rate", None) if perf else None
    claims_rate = 100
    if claims_rate_raw is not None:
        try:
            claims_rate = int(float(str(claims_rate_raw).replace("%", "").strip()))
        except (ValueError, TypeError):
            claims_rate = 100

    response_time_val = getattr(perf, "response_time", None) if perf else None

    state_code = getattr(profile, "state_code", "gj")
    try:
        full_profile_url = reverse(
            "agents:agent_public_profile_state_direct",
            kwargs={"state_code": state_code, "slug": agent_slug},
        )
    except Exception:
        full_profile_url = f"/{state_code}/{agent_slug}/"

    card_url = request.build_absolute_uri(
        reverse("agents:agent_public_card", kwargs={"slug": agent_slug})
    )

    from apps.agents.services.og_meta import profile_og_context

    ctx = {
        "agent": agent,
        "profile": profile,
        "agent_plan": agent_plan,
        "agentDisplayName": display_name,
        "agent_slug": agent_slug,
        "card_config": card_cfg,
        "agency_name": agency_name,
        "agency_logo_url": profile.agency_logo_url if profile else None,
        "card_tagline": card_tagline,
        "card_bio": card_bio,
        "card_theme_color": theme_color,
        "card_theme_color_rgb": theme_color_rgb,
        "card_banner_css": card_banner_css,
        "show_call": resolve_effective_section_visibility(
            "policy_call", card_cfg.get("show_call", True), studio_cfg
        ),
        "show_whatsapp": resolve_effective_section_visibility(
            "policy_whatsapp", card_cfg.get("show_whatsapp", True), studio_cfg
        ),
        "show_email": resolve_effective_section_visibility(
            "policy_email", card_cfg.get("show_email", True), studio_cfg
        ),
        "show_address": resolve_effective_section_visibility(
            "policy_address", card_cfg.get("show_address", True), studio_cfg
        ),
        "show_save_contact": resolve_effective_section_visibility(
            "policy_save_contact", card_cfg.get("show_save_contact", True), studio_cfg
        ),
        "show_lead_form": resolve_effective_section_visibility(
            "policy_lead_form", card_cfg.get("show_lead_form", True), studio_cfg
        ),
        "show_services": resolve_effective_section_visibility(
            "policy_services", card_cfg.get("show_services", True), studio_cfg
        ),
        "show_reviews": resolve_effective_section_visibility(
            "policy_reviews", card_cfg.get("show_reviews", True), studio_cfg
        ),
        "show_qr_card": resolve_effective_section_visibility(
            "policy_qr_card", card_cfg.get("show_qr_card", True), studio_cfg
        ),
        "show_powered_by_badge": bool(studio_cfg.get("show_powered_by_badge", True)),
        "powered_by_text": studio_cfg.get("powered_by_text", "Powered by PadosiAgent"),
        "powered_by_url": studio_cfg.get("powered_by_url", "/"),
        "custom_button_label": (card_cfg.get("custom_button_label") or "").strip(),
        "custom_button_url": _safe_card_link(card_cfg.get("custom_button_url")),
        "qr_type_label": QR_TYPE_LABELS["card"],
        "mobile_number": mobile_raw,
        "whatsapp_number": whatsapp_raw,
        "call_url": call_url,
        "whatsapp_url": whatsapp_url,
        "google_maps_url": google_maps_url,
        "office_address": office_address,
        "state": state_name,
        "pincode": pincode,
        "experience_years": exp_years,
        "profession": profession,
        "languages_list": languages_list,
        "social_links": social_links,
        "specialties": specialties,
        "average_rating": avg_rating,
        "reviews_count": reviews_count,
        "has_reviews": (reviews_count > 0),
        "performance": perf,
        "has_verified_claims": has_verified_claims,
        "claims_settled": claims_settled,
        "claims_rate": claims_rate,
        "response_time_val": response_time_val,
        "brand_logo_url": _brand_logo_url(),
        "vcard_url": reverse("agents:agent_card_vcf", kwargs={"slug": agent_slug}),
        "lead_submit_url": reverse(
            "agents:agent_card_lead_submit", kwargs={"slug": agent_slug}
        ),
        "connect_url": reverse(
            "agents:agent_card_connect", kwargs={"slug": agent_slug}
        ),
        "card_qr_url": reverse(
            "agents:agent_card_pure_qr", kwargs={"slug": agent_slug}
        ),
        "card_qr_download_url": reverse(
            "agents:agent_card_pure_qr", kwargs={"slug": agent_slug}
        )
        + "?download=1",
        "full_profile_url": full_profile_url,
        "review_url": reverse(
            "agents:agent_public_review", kwargs={"slug": agent_slug}
        ),
        "card_share_url": card_url,
        "card_share_title": f"{display_name} — Digital Visiting Card",
        "card_share_text": f"Connect with {display_name} ({agency_name or 'Insurance Advisor'}): {card_url}",
        "hide_header": True,
        "hide_footer": True,
        "hide_chatbot": True,
    }
    ctx.update(profile_og_context(request, agent, display_name=display_name))

    # Track public view impression
    if not is_privileged:
        try:
            from apps.agents.models import AgentProfileView

            AgentProfileView.record_view(agent)
            from apps.wa_agent_bot.services.notification_service import (
                notify_agent_profile_view,
            )

            notify_agent_profile_view(request, agent.id)
        except Exception:
            pass

    return render(request, "agents/public_agent_card.html", ctx)


@require_POST
def agent_card_connect(request, slug):
    """Take the visitor's name and mobile, store the lead on this agent, then return Call or WhatsApp.

    The public card never includes the agent's number. This is the only way to receive it.
    """
    from django.http import JsonResponse
    from django.core.cache import cache
    from django.utils import timezone
    from apps.home.models import SiteSetting
    from apps.agents.models import AgentLead
    from apps.admin_panel.middleware import ThreatMonitorMiddleware, is_ip_blocked

    raw_flag = SiteSetting.get_value("agent_digital_card_enabled", True)
    if raw_flag is not None and str(raw_flag).strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return JsonResponse(
            {"success": False, "message": "This visiting card is not accepting contacts right now."},
            status=403,
        )

    agent = _resolve_agent_by_slug(slug)
    if not agent or (
        _hidden_from_public(agent) and not _card_viewer_is_privileged(request, agent)
    ):
        return JsonResponse({"success": False, "message": "Agent not found."}, status=404)

    client_ip = ThreatMonitorMiddleware.get_client_ip(request)
    if is_ip_blocked(client_ip):
        return JsonResponse({"success": False, "message": "Access denied."}, status=403)

    # Filled only by bots. The field is not visible on the card.
    if (request.POST.get("company_website") or "").strip():
        return JsonResponse(
            {"success": False, "message": "Could not continue. Please try again."},
            status=400,
        )

    interaction = (request.POST.get("interaction_type") or "").strip()
    if interaction not in ("call", "whatsapp", "save"):
        return JsonResponse(
            {"success": False, "message": "Choose Call or WhatsApp to continue."},
            status=400,
        )

    customer_name = (
        request.POST.get("customer_name") or request.POST.get("fullname") or ""
    ).strip()
    customer_name = re.sub(r"\s+", " ", customer_name)[:80]
    if len(customer_name) < 2 or not re.search(r"[A-Za-z]", customer_name):
        return JsonResponse(
            {"success": False, "message": "Please enter your name."}, status=400
        )

    clean_mobile = re.sub(
        r"[^0-9]",
        "",
        request.POST.get("customer_mobile") or request.POST.get("mobile") or "",
    )
    if len(clean_mobile) > 10 and clean_mobile.startswith("91"):
        clean_mobile = clean_mobile[-10:]
    if not re.fullmatch(r"[6-9][0-9]{9}", clean_mobile):
        return JsonResponse(
            {"success": False, "message": "Please enter a valid 10-digit mobile number."},
            status=400,
        )

    rl_keys = (
        (f"rl_card_connect_10m_{client_ip}", 8, 10 * 60),
        (f"rl_card_connect_day_{client_ip}", 30, 24 * 60 * 60),
    )
    if any((cache.get(key, 0) or 0) >= limit for key, limit, _window in rl_keys):
        return JsonResponse(
            {
                "success": False,
                "message": "Too many attempts from your network. Please try again later.",
            },
            status=429,
        )

    profile = agent.get_primary_profile()
    stored_type = "save_contact" if interaction == "save" else interaction
    url = _card_contact_url(request, agent, profile, interaction, customer_name)
    if not url:
        return JsonResponse(
            {
                "success": False,
                "message": "This advisor has not added that contact method yet.",
            },
            status=404,
        )

    ten_mins_ago = timezone.now() - timezone.timedelta(minutes=10)
    already = AgentLead.objects.filter(
        agent=agent,
        customer_mobile=clean_mobile,
        interaction_type=stored_type,
        created_at__gte=ten_mins_ago,
    ).exists()
    if not already:
        notes = {
            "call": "Asked to call you from your visiting card.",
            "whatsapp": "Asked to WhatsApp you from your visiting card.",
            "save_contact": "Saved your visiting card to their phone.",
        }[stored_type]
        lead = AgentLead.objects.create(
            agent=agent,
            customer_name=customer_name,
            customer_mobile=clean_mobile,
            interaction_type=stored_type,
            lead_status="new",
            service_type="Digital Visiting Card",
            enquiry_requirements=notes,
            source_page="digital-card",
            ip_address=client_ip,
        )
        for key, _limit, window in rl_keys:
            try:
                if not cache.add(key, 1, timeout=window):
                    cache.incr(key)
            except Exception:
                logger.warning("Card connect rate-limit counter update failed", exc_info=True)
        try:
            from apps.wa_agent_bot.services.notification_service import notify_agent_new_lead

            notify_agent_new_lead(lead)
        except Exception:
            logger.warning("Card connect lead alert failed", exc_info=True)

    _mark_card_phone_unlocked(request, agent.id)
    return JsonResponse({"success": True, "url": url})


@require_GET
def agent_card_vcf_download(request, slug):
    """Download RFC 2426 vCard 3.0 file for 1-Tap Save to Phone Contacts."""
    from apps.home.models import SiteSetting

    raw_flag = SiteSetting.get_value("agent_digital_card_enabled", True)
    if raw_flag is not None and str(raw_flag).strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        raise Http404("Digital Card is disabled")

    from apps.agents.services.account_auth import public_binary_unavailable_or_404

    agent = _resolve_agent_by_slug(slug)
    if not agent:
        raise Http404("Agent not found")
    if _hidden_from_public(agent) and not _card_viewer_is_privileged(request, agent):
        return public_binary_unavailable_or_404(request, agent)
    profile = agent.get_primary_profile()
    if profile is None:
        raise Http404("Agent profile not found")

    name = (
        (profile.display_name if profile else "")
        or agent.fullname
        or "Insurance Advisor"
    )
    parts = name.strip().split(" ", 1)
    first_name = parts[0]
    last_name = parts[1] if len(parts) > 1 else ""

    mobile = getattr(agent, "mobile", "") or getattr(profile, "whatsapp", "") or ""
    email = getattr(agent, "email", "") or ""
    agency = getattr(profile, "agency_name", "") or "PadosiAgent"
    address = (
        getattr(profile, "office_address", "") or getattr(profile, "address", "") or ""
    )
    city = getattr(agent, "city", "") or ""
    state = getattr(agent, "state", "") or ""
    pincode = (
        getattr(agent, "agent_pincode", "") or getattr(profile, "pincode", "") or ""
    )
    license_no = (getattr(profile, "license_number", "") or "") if getattr(profile, "show_license_number", True) else ""

    state_code = getattr(profile, "state_code", "gj")
    agent_slug = (
        getattr(profile, "slug", None)
        or getattr(agent, "agent_slug", None)
        or str(slug)
    )
    try:
        profile_url = request.build_absolute_uri(
            reverse(
                "agents:agent_public_profile_state_direct",
                kwargs={"state_code": state_code, "slug": agent_slug},
            )
        )
    except Exception:
        profile_url = request.build_absolute_uri(f"/{state_code}/{agent_slug}/")

    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"FN;CHARSET=UTF-8:{name}",
        f"N;CHARSET=UTF-8:{last_name};{first_name};;;",
        f"ORG;CHARSET=UTF-8:{agency}",
        "TITLE;CHARSET=UTF-8:Certified Insurance Advisor",
    ]
    if _card_phone_unlocked(request, agent):
        if mobile:
            lines.append(f"TEL;TYPE=CELL,VOICE;CHARSET=UTF-8:{mobile}")
        if email:
            lines.append(f"EMAIL;TYPE=PREF,INTERNET:{email}")
    if profile_url:
        lines.append(f"URL;CHARSET=UTF-8:{profile_url}")
    if address or city or state or pincode:
        lines.append(
            f"ADR;TYPE=WORK;CHARSET=UTF-8:;;{address};{city};{state};{pincode};India"
        )
    note_parts = ["Registered Insurance Advisor on PadosiAgent"]
    if license_no:
        note_parts.append(f"IRDAI License: {license_no}")
    lines.append(f"NOTE;CHARSET=UTF-8:{' | '.join(note_parts)}")
    lines.append("END:VCARD")

    vcf_content = "\r\n".join(lines) + "\r\n"
    response = HttpResponse(
        vcf_content.encode("utf-8"), content_type="text/vcard; charset=utf-8"
    )
    safe_name = re.sub(r"[^A-Za-z0-9_-]+", "-", agent_slug).strip("-") or "advisor"
    response["Content-Disposition"] = (
        f'attachment; filename="PadosiAgent-{safe_name}.vcf"'
    )
    response["Cache-Control"] = "no-cache, no-store, must-revalidate"
    try:
        from apps.event_referral.models import TrialAgentActivityLog
        TrialAgentActivityLog.log(
            agent=agent,
            activity_type=TrialAgentActivityLog.ACTIVITY_VCF_DOWNLOAD,
            title='Contact (VCF) Saved',
            description='Client downloaded VCF contact to phone',
            request=request,
        )
    except Exception:
        pass
    return response



def agent_card_lead_submit(request, slug):
    """Direct Lead Enquiry Submission from Agent Smart Digital Visiting Card."""
    from django.http import JsonResponse
    from apps.home.models import SiteSetting
    from apps.agents.models import AgentLead, AgentDeviceToken
    from django.utils import timezone
    from apps.admin_panel.middleware import ThreatMonitorMiddleware, is_ip_blocked

    if request.method != "POST":
        return JsonResponse(
            {"success": False, "message": "Invalid request method."}, status=405
        )

    raw_flag = SiteSetting.get_value("agent_digital_card_enabled", True)
    if raw_flag is not None and str(raw_flag).strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        return JsonResponse(
            {
                "success": False,
                "message": "Digital Card enquiry is currently disabled.",
            },
            status=403,
        )

    agent = _resolve_agent_by_slug(slug)
    if not agent or (
        _hidden_from_public(agent) and not _card_viewer_is_privileged(request, agent)
    ):
        return JsonResponse(
            {"success": False, "message": "Agent not found."}, status=404
        )

    client_ip = ThreatMonitorMiddleware.get_client_ip(request)
    if is_ip_blocked(client_ip):
        return JsonResponse({"success": False, "message": "Access denied."}, status=403)

    from django.core.cache import cache

    # Each enquiry fires Brevo email + FCM + WhatsApp: cap per IP (burst window + daily).
    rl_lead_keys = (
        (f"rl_card_lead_10m_{client_ip}", 5, 10 * 60),
        (f"rl_card_lead_day_{client_ip}", 20, 24 * 60 * 60),
    )
    if any((cache.get(key, 0) or 0) >= limit for key, limit, _window in rl_lead_keys):
        return JsonResponse(
            {
                "success": False,
                "message": "Too many enquiries submitted from your network. Please try again later.",
            },
            status=429,
        )

    customer_name = (
        request.POST.get("customer_name") or request.POST.get("name") or ""
    ).strip()
    customer_mobile = (
        request.POST.get("customer_mobile")
        or request.POST.get("mobile")
        or request.POST.get("contact")
        or ""
    ).strip()
    customer_email = (
        request.POST.get("customer_email") or request.POST.get("email") or ""
    ).strip()
    customer_pincode = (
        request.POST.get("customer_pincode") or request.POST.get("pincode") or ""
    ).strip()
    insurance_type = (request.POST.get("insurance_type") or "").strip()
    service_type = (
        request.POST.get("service_type") or request.POST.get("requirement") or ""
    ).strip()
    message = (request.POST.get("message") or request.POST.get("notes") or "").strip()

    if not customer_name:
        return JsonResponse(
            {"success": False, "message": "Please enter your full name."}, status=400
        )

    clean_mobile = re.sub(r"[^0-9]", "", customer_mobile)
    if len(clean_mobile) < 10:
        return JsonResponse(
            {
                "success": False,
                "message": "Please enter a valid 10-digit mobile number.",
            },
            status=400,
        )
    if len(clean_mobile) > 10 and clean_mobile.startswith("91"):
        clean_mobile = clean_mobile[-10:]

    # Deduplication (10 minute window for same mobile + agent)
    ten_mins_ago = timezone.now() - timezone.timedelta(minutes=10)
    if AgentLead.objects.filter(
        agent=agent, customer_mobile=clean_mobile, created_at__gte=ten_mins_ago
    ).exists():
        return JsonResponse(
            {
                "success": True,
                "message": "We have already received your enquiry. The advisor will connect with you shortly!",
                "already_submitted": True,
            }
        )

    enquiry_reqs_parts = []
    if service_type:
        enquiry_reqs_parts.append(f"Requirement: {service_type}")
    if insurance_type:
        enquiry_reqs_parts.append(f"Insurance: {insurance_type}")
    if message:
        enquiry_reqs_parts.append(f"Message: {message}")
    enquiry_requirements = (
        " | ".join(enquiry_reqs_parts) if enquiry_reqs_parts else "Digital Card Enquiry"
    )

    lead = AgentLead.objects.create(
        agent=agent,
        customer_name=customer_name,
        customer_mobile=clean_mobile,
        customer_email=customer_email or None,
        customer_pincode=customer_pincode or None,
        insurance_type=insurance_type or "General Insurance",
        service_type=service_type or "Enquiry",
        enquiry_requirements=enquiry_requirements,
        interaction_type="digital_card_enquiry",
        lead_status="new",
        source_page="digital-card",
        ip_address=client_ip,
    )

    # add/incr is atomic and keeps the window fixed (set() restarted it on every lead).
    for key, _limit, window in rl_lead_keys:
        try:
            if not cache.add(key, 1, timeout=window):
                cache.incr(key)
        except Exception:
            logger.warning("Card lead rate-limit counter update failed", exc_info=True)

    from apps.wa_agent_bot.services.notification_service import notify_agent_new_lead

    notify_agent_new_lead(lead)

    # Dispatch FCM push notification to agent devices
    try:
        tokens = list(
            AgentDeviceToken.objects.filter(agent_id=agent.id).values_list(
                "token", flat=True
            )
        )
        tokens = [t for t in tokens if t]
        if tokens:
            from apps.agents.services.fcm import FcmService
            import threading

            title = "New Lead via Digital Visiting Card! 📇"
            body = f"{customer_name} ({clean_mobile}) is inquiring about {insurance_type or 'Insurance'}."
            thread = threading.Thread(
                target=FcmService().send_to_tokens,
                args=(
                    tokens,
                    title,
                    body,
                    {
                        "url": "/agent/dashboard",
                        "lead_id": str(lead.id),
                    },
                ),
            )
            thread.daemon = True
            thread.start()
    except Exception as e:
        logger.error(f"FCM push notification failed for card lead: {e}")

    # Dispatch email notification to advisor in background thread
    if getattr(agent, "email", None):
        try:
            import html
            from apps.agents.services.brevo import email_service
            import threading

            safe_advisor_name = html.escape(agent.fullname or "Advisor")
            safe_cust_name = html.escape(customer_name)
            safe_mobile = html.escape(clean_mobile)
            safe_pincode = html.escape(customer_pincode or "Not specified")
            safe_insurance_type = html.escape(insurance_type or "General Insurance")
            safe_service_type = html.escape(service_type or "Enquiry")
            safe_message = html.escape(message or "None")

            def _send_lead_email():
                try:
                    subject = (
                        f"New Client Enquiry: {safe_cust_name} via Digital Visiting Card"
                    )
                    html_content = f"""
                    <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; padding: 20px; border: 1px solid #e2e8f0; border-radius: 8px;">
                        <h2 style="color: #0b1f4d; margin-top: 0;">📇 New Lead via Digital Visiting Card!</h2>
                        <p>Hello <strong>{safe_advisor_name}</strong>,</p>
                        <p>A client submitted an enquiry through your Smart Digital Visiting Card on PadosiAgent:</p>
                        <table style="width: 100%; border-collapse: collapse; margin: 20px 0;">
                            <tr style="background-color: #f8fafc;"><td style="padding: 10px; font-weight: bold; border: 1px solid #e2e8f0;">Name</td><td style="padding: 10px; border: 1px solid #e2e8f0;">{safe_cust_name}</td></tr>
                            <tr><td style="padding: 10px; font-weight: bold; border: 1px solid #e2e8f0;">Phone</td><td style="padding: 10px; border: 1px solid #e2e8f0;"><a href="tel:+91{safe_mobile}" style="color: #10b981; font-weight: bold;">+91 {safe_mobile}</a></td></tr>
                            <tr style="background-color: #f8fafc;"><td style="padding: 10px; font-weight: bold; border: 1px solid #e2e8f0;">Pincode</td><td style="padding: 10px; border: 1px solid #e2e8f0;">{safe_pincode}</td></tr>
                            <tr><td style="padding: 10px; font-weight: bold; border: 1px solid #e2e8f0;">Insurance Type</td><td style="padding: 10px; border: 1px solid #e2e8f0;">{safe_insurance_type}</td></tr>
                            <tr style="background-color: #f8fafc;"><td style="padding: 10px; font-weight: bold; border: 1px solid #e2e8f0;">Requirement</td><td style="padding: 10px; border: 1px solid #e2e8f0;">{safe_service_type}</td></tr>
                            <tr><td style="padding: 10px; font-weight: bold; border: 1px solid #e2e8f0;">Message</td><td style="padding: 10px; border: 1px solid #e2e8f0;">{safe_message}</td></tr>
                        </table>
                    </div>
                    """
                    email_service.send_generic(
                        agent.email, agent.fullname or "Advisor", subject, html_content
                    )
                except Exception as mail_err:
                    logger.warning(f"Card lead email dispatch failed: {mail_err}")

            m_thread = threading.Thread(target=_send_lead_email)
            m_thread.daemon = True
            m_thread.start()
        except Exception:
            pass

    advisor_name = agent.fullname or "the advisor"
    try:
        from apps.event_referral.models import TrialAgentActivityLog
        TrialAgentActivityLog.log(
            agent=agent,
            activity_type=TrialAgentActivityLog.ACTIVITY_LEAD_RECEIVED,
            title='Lead Received from Card',
            description=f'Client enquiry from {customer_name} ({clean_mobile})',
            details={
                'name': customer_name,
                'phone': clean_mobile,
                'insurance_type': insurance_type,
                'service_type': service_type,
                'lead_id': lead.id,
            },
            request=request,
        )
    except Exception:
        pass
    return JsonResponse(
        {
            "success": True,
            "message": f"Thank you {customer_name}! Your enquiry has been received. {advisor_name} will get in touch with you shortly.",
            "lead_id": lead.id,
        }
    )



@require_GET
def agent_card_pure_qr_image(request, slug):
    """Generate pure, clean QR code for digital business card (no poster, no branding borders)."""
    import io
    import qrcode
    from apps.home.models import SiteSetting
    from django.core.cache import cache

    raw_flag = SiteSetting.get_value("agent_digital_card_enabled", True)
    if raw_flag is not None and str(raw_flag).strip().lower() not in (
        "1",
        "true",
        "yes",
        "on",
    ):
        raise Http404("Digital Card is disabled")

    from apps.agents.services.account_auth import public_binary_unavailable_or_404

    agent = _resolve_agent_by_slug(slug)
    if not agent:
        raise Http404("Agent not found")
    if _hidden_from_public(agent) and not _card_viewer_is_privileged(request, agent):
        return public_binary_unavailable_or_404(request, agent)

    profile = agent.get_primary_profile()
    agent_slug = (
        (getattr(profile, "slug", None) if profile else None)
        or getattr(agent, "agent_slug", None)
        or str(slug)
    )

    download = request.GET.get("download") in ("1", "true", "yes")

    cache_key = f"pure_card_qr:{agent_slug}:v2"
    png_bytes = cache.get(cache_key)
    if not png_bytes:
        card_url = request.build_absolute_uri(
            reverse("agents:agent_public_card", kwargs={"slug": agent_slug})
        )
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=12,
            border=2,
        )
        qr.add_data(card_url)
        qr.make(fit=True)
        img = qr.make_image(fill_color=(0, 0, 0), back_color=(255, 255, 255)).convert(
            "RGB"
        )
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        png_bytes = buf.getvalue()
        cache.set(cache_key, png_bytes, 86400)

    filename = f"QR-{agent_slug}-card.png"
    return _png_response(png_bytes, filename, download=download)


@require_POST
def agent_save_card_customization(request):
    """Save agent's personal customizations for their Smart Digital Visiting Card."""
    from django.http import JsonResponse
    from apps.home.models import SiteSetting
    from django.core.files.storage import default_storage
    from django.core.files.base import ContentFile
    import time

    raw_flag = SiteSetting.get_value("agent_digital_card_enabled", False)
    if str(raw_flag).strip().lower() not in ("1", "true", "yes", "on"):
        return JsonResponse(
            {
                "status": "error",
                "message": "Digital Visiting Card feature is currently disabled by administrator.",
            },
            status=403,
        )

    if not request.user.is_authenticated:
        return JsonResponse(
            {"status": "error", "message": "Authentication required."}, status=401
        )

    agent = _logged_in_agent(request)
    if not agent:
        return JsonResponse(
            {"status": "error", "message": "Agent account not found."}, status=404
        )

    profile = agent.get_primary_profile()
    if not profile:
        from apps.agents.models import AgentProfile

        profile, _ = AgentProfile.objects.get_or_create(agent=agent)

    cfg = profile.get_card_config()

    # 1. Agency name, Tagline, & Bio
    agency_name = (request.POST.get("agency_name") or "").strip()
    tagline = (request.POST.get("card_tagline") or "").strip()
    bio = (request.POST.get("card_bio") or "").strip()

    if len(agency_name) > 255:
        agency_name = agency_name[:255]
    if len(tagline) > 255:
        tagline = tagline[:255]
    if len(bio) > 1000:
        bio = bio[:1000]

    profile.agency_name = agency_name
    profile.card_tagline = tagline
    cfg["agency_name"] = agency_name
    cfg["tagline"] = tagline
    cfg["bio"] = bio

    # 2. Theme color
    theme_color = (request.POST.get("theme_color") or "").strip()
    if re.match(r"^#[A-Fa-f0-9]{6}$", theme_color):
        cfg["theme_color"] = theme_color

    # 3. Banner style
    allowed_banner_styles = {
        "profile",
        "gradient_navy",
        "gradient_emerald",
        "gradient_indigo",
        "gradient_sunset",
        "gradient_purple",
        "custom",
    }
    banner_style = request.POST.get("banner_style", "").strip()
    if banner_style in allowed_banner_styles:
        cfg["banner_style"] = banner_style

    # 4. WhatsApp message
    whatsapp_msg = (request.POST.get("whatsapp_msg") or "").strip()
    if len(whatsapp_msg) > 500:
        whatsapp_msg = whatsapp_msg[:500]
    cfg["whatsapp_msg"] = whatsapp_msg
    from apps.home.services.message_languages import clean_translations

    cfg["whatsapp_msg_i18n"] = clean_translations(
        request.POST.get("whatsapp_msg_i18n"), max_length=500
    )

    # 5. Toggles
    def parse_bool(key, default=True):
        val = request.POST.get(key)
        if val is None:
            return default
        return str(val).strip().lower() in ("1", "true", "on", "yes")

    cfg["show_call"] = parse_bool("show_call", True)
    cfg["show_whatsapp"] = parse_bool("show_whatsapp", True)
    cfg["show_email"] = parse_bool("show_email", True)
    cfg["show_address"] = parse_bool("show_address", True)
    cfg["show_save_contact"] = parse_bool("show_save_contact", True)
    cfg["show_lead_form"] = parse_bool("show_lead_form", True)
    cfg["show_services"] = parse_bool("show_services", True)
    cfg["show_reviews"] = parse_bool("show_reviews", True)
    cfg["show_qr_card"] = parse_bool("show_qr_card", True)

    # 6. Custom action button
    custom_label = (request.POST.get("custom_button_label") or "").strip()
    custom_url = (request.POST.get("custom_button_url") or "").strip()
    if len(custom_label) > 100:
        custom_label = custom_label[:100]
    if len(custom_url) > 500:
        custom_url = custom_url[:500]
    if custom_url:
        # Browsers drop tabs/newlines inside a scheme ("java\tscript:").
        lower_url = re.sub(r"[\x00-\x20\x7f]+", "", custom_url).lower()
        if lower_url.startswith(("javascript:", "data:", "vbscript:")):
            custom_url = ""
        elif not lower_url.startswith(("http://", "https://")):
            custom_url = f"https://{custom_url.lstrip('/')}"
    cfg["custom_button_label"] = custom_label
    cfg["custom_button_url"] = custom_url

    # 7. File Uploads: Agency Logo
    from apps.agents.utils.file_validation import validate_profile_photo

    if request.POST.get("remove_agency_logo") == "1":
        if profile.agency_logo_path:
            try:
                if default_storage.exists(profile.agency_logo_path):
                    default_storage.delete(profile.agency_logo_path)
            except Exception:
                pass
        profile.agency_logo_path = None
    elif "agency_logo" in request.FILES:
        logo_file = request.FILES["agency_logo"]
        logo_bytes = b"".join(logo_file.chunks())
        ok, err, safe_ext = validate_profile_photo(logo_bytes, logo_file.name)
        if not ok:
            return JsonResponse(
                {"status": "error", "message": f"Invalid agency logo: {err}"},
                status=400,
            )
        if profile.agency_logo_path:
            try:
                if default_storage.exists(profile.agency_logo_path):
                    default_storage.delete(profile.agency_logo_path)
            except Exception:
                pass
        logo_filename = (
            f"app/public/agency_logos/agent_{agent.id}_{int(time.time())}{safe_ext}"
        )
        saved_logo_path = default_storage.save(logo_filename, ContentFile(logo_bytes))
        profile.agency_logo_path = saved_logo_path

    # 8. File Uploads: Custom Card Banner
    if request.POST.get("remove_card_banner") == "1":
        old_banner = cfg.get("custom_banner_path")
        if old_banner:
            try:
                if default_storage.exists(old_banner):
                    default_storage.delete(old_banner)
            except Exception:
                pass
        cfg["custom_banner_path"] = ""
        if cfg.get("banner_style") == "custom":
            cfg["banner_style"] = "profile"
    elif "custom_banner" in request.FILES:
        banner_file = request.FILES["custom_banner"]
        banner_bytes = b"".join(banner_file.chunks())
        ok, err, safe_ext = validate_profile_photo(banner_bytes, banner_file.name)
        if not ok:
            return JsonResponse(
                {"status": "error", "message": f"Invalid banner: {err}"}, status=400
            )
        old_banner = cfg.get("custom_banner_path")
        if old_banner:
            try:
                if default_storage.exists(old_banner):
                    default_storage.delete(old_banner)
            except Exception:
                pass
        banner_filename = (
            f"app/public/card_banners/agent_{agent.id}_{int(time.time())}{safe_ext}"
        )
        saved_banner_path = default_storage.save(
            banner_filename, ContentFile(banner_bytes)
        )
        cfg["custom_banner_path"] = saved_banner_path
        cfg["banner_style"] = "custom"

    profile.card_config = cfg
    profile.save()

    return JsonResponse(
        {
            "status": "success",
            "success": True,
            "message": "Digital Visiting Card customizations saved successfully!",
            "config": profile.get_card_config(),
            "agency_logo_url": profile.agency_logo_url or "",
            "card_banner_css": profile.card_banner_css,
            "agency_name": profile.agency_name or "",
            "card_tagline": profile.card_tagline or "",
        }
    )


def _brand_logo_url():
    from django.templatetags.static import static
    from apps.home.models import SiteSetting

    logo = str(SiteSetting.get_value("site_logo", "") or "").strip()
    if (
        logo.startswith("http://")
        or logo.startswith("https://")
        or logo.startswith("/")
    ):
        return logo
    if logo:
        return logo if logo.startswith("static/") else f"/static/{logo.lstrip('/')}"
    return static("img/logo.png")


def advisor_review_context(request, agent):
    profile = (
        agent.get_primary_profile() if hasattr(agent, "get_primary_profile") else None
    )
    slug = (
        (getattr(profile, "slug", None) if profile else None)
        or getattr(agent, "agent_slug", None)
        or str(agent.id)
    )
    name = (
        (getattr(profile, "display_name", None) if profile else None)
        or agent.fullname
        or "Insurance Advisor"
    )
    photo = ""
    if profile:
        photo = getattr(profile, "profile_photo_url", "") or ""
    if not photo:
        from django.templatetags.static import static as static_url

        photo = static_url("img/avatar-icon.jpg")
    designation = "Insurance Advisor"
    if profile and getattr(profile, "agency_name", None):
        designation = f"Insurance Advisor · {profile.agency_name}"
    review_url = request.build_absolute_uri(
        reverse("agents:agent_public_review", kwargs={"slug": slug})
    )
    display_host = review_url.replace("https://", "").replace("http://", "").rstrip("/")
    return {
        "agent": agent,
        "profile": profile,
        "advisor_name": name,
        "advisor_designation": designation,
        "advisor_image": photo,
        "advisor_slug": slug,
        "review_url": review_url,
        "review_url_display": display_host,
        "brand_logo_url": _brand_logo_url(),
        "hide_header": True,
        "hide_footer": True,
        "hide_eligibility_popup": True,
    }


@require_GET
def public_review_page(request, slug):
    agent = _resolve_agent_by_slug(slug)
    if not agent:
        raise Http404("Agent not found")
    from apps.agents.services.account_auth import (
        public_agent_is_hidden,
        render_public_profile_unavailable,
    )
    if public_agent_is_hidden(request, agent):
        return render_public_profile_unavailable(request, agent)
    profile = agent.get_primary_profile()
    if profile is None:
        raise Http404("Agent profile not found")
    is_visible = bool(
        getattr(profile, "is_profile_visible", False)
        or getattr(profile, "is_card_visible", False)
    )
    if agent.status in ("inactive", "suspended", "deleted") or not is_visible:
        return render_public_profile_unavailable(request, agent)

    context = advisor_review_context(request, agent)
    state_code = (
        agent.state_code()
        if callable(getattr(agent, "state_code", None))
        else getattr(agent, "state_code", "gj")
    ) or "gj"
    try:
        profile_path = reverse(
            "agents:agent_public_profile_state_direct",
            kwargs={"state_code": state_code, "slug": context["advisor_slug"]},
        )
    except Exception:
        profile_path = f"/{state_code}/{context['advisor_slug']}/"
    context.update(
        {
            "hide_header": False,
            "hide_footer": False,
            "review_post_url": reverse(
                "agents:agent_store_review", kwargs={"slug": context["advisor_slug"]}
            ),
            "profile_reviews_url": profile_path + "?submitted=1#reviews-section",
            "is_guest": not request.user.is_authenticated,
        }
    )
    return render(request, "agents/public_review.html", context)


@require_GET
def public_review_card(request, slug):
    agent = _resolve_agent_by_slug(slug)
    if not agent:
        raise Http404("Agent not found")
    from apps.agents.services.account_auth import (
        public_agent_is_hidden,
        render_public_profile_unavailable,
    )
    if public_agent_is_hidden(request, agent):
        return render_public_profile_unavailable(request, agent)
    owner = _logged_in_agent(request)
    is_owner = bool(owner and owner.id == agent.id)
    if is_owner:
        _ensure_profile(agent)
    profile = agent.get_primary_profile()
    if profile is None:
        raise Http404("Agent profile not found")
    is_visible = bool(
        getattr(profile, "is_profile_visible", False)
        or getattr(profile, "is_card_visible", False)
    )
    if not is_owner and (
        agent.status in ("inactive", "suspended", "deleted") or not is_visible
    ):
        return render_public_profile_unavailable(request, agent)
    context = advisor_review_context(request, agent)
    context["is_owner"] = is_owner
    return render(request, "agents/review_card.html", context)


@login_required(login_url="agents:agent_login")
@require_GET
def agent_review_card_redirect(request):
    from django.shortcuts import redirect
    from django.urls import reverse

    agent = _logged_in_agent(request)
    if not agent:
        raise Http404("Agent not found")
    slug = getattr(agent, "agent_slug", None) or str(agent.id)
    return redirect(reverse("agents:agent_review_card", kwargs={"slug": slug}))
