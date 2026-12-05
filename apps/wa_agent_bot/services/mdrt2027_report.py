"""The Mission 2027 playbook (121 pages) and client calendar: data for the admin-side generator, its translations, the sales QR, sending.

The PDF itself is drawn in the admin's browser (static/js/mdrt_playbook_kit.js) because only the browser shapes
Indian scripts correctly; the server supplies the data and translations, then sends the uploaded PDF.
"""

import html
import json
import logging
import os
import re

from django.conf import settings

from apps.home.models.site_setting import SiteSetting
from apps.home.services.message_languages import LANGUAGE_CODES, LANGUAGE_NAMES

from ..models import MdrtReportTranslation
from . import mdrt2027

logger = logging.getLogger(__name__)

SALES_QR_SETTING = "mdrt2027_sales_qr_id"
MAX_PDF_BYTES = 25 * 1024 * 1024
BATCH = 40

# What goes with the PDF; translated through the same dictionary as the report.
WA_CAPTION = "Namaste {0}, here is your Mission 2027 report for {1}. All the best for 2027! – Team PadosiAgent"
EMAIL_SUBJECT = "{0}, your Mission 2027 report for {1}"
EMAIL_BODY = (
    "Dear {0},\n\nThank you for visiting the PadosiAgent stall. Your Mission 2027 report for {1} is attached: "
    "roadmap, frameworks and tools for every month of 2027.\n\nWarm regards,\nTeam PadosiAgent"
)


def site_url():
    return (getattr(settings, "APP_URL", "") or "https://www.padosiagent.com").rstrip(
        "/"
    )


# ── dynamic "Talk to sales" QR (Admin → QR Code Generator → changeable links) ─────────────────
def sales_qr():
    """The QrLink printed in every report. Created once; the admin can change its link and message later."""
    from apps.admin_panel.models.qr_link import QrLink

    link = QrLink.objects.filter(
        pk=SiteSetting.get_value(SALES_QR_SETTING, 0) or 0
    ).first()
    if link is None:
        number = "".join(c for c in mdrt2027.callback_number() if c.isdigit())
        link = QrLink.objects.create(
            title="MDRT 2027 report – Talk to sales",
            target_url=f"https://wa.me/{number}",
            pre_text="Hi PadosiAgent, I came from my Mission MDRT 2027 report. Please call me.",
        )
        SiteSetting.set_value(SALES_QR_SETTING, link.pk, group="whatsapp")
    return link


# ── live plans for page 17 ───────────────────────────────────────────────────────────
PLAN_FEATURES = (
    ("Listed in the agent directory", "is_listed_in_directory"),
    ("New business leads", "show_new_business_leads"),
    ("Social media on profile", "show_social_media"),
    ("Portfolio", "show_portfolio"),
    ("Google review tools", "show_review_management"),
    ("Priority support", "premium_priority_support"),
)


def live_plans():
    from apps.agents.models import SubscriptionPlan

    plans = []
    for p in SubscriptionPlan.objects.filter(is_active=True).order_by(
        "sort_order", "id"
    )[:5]:
        price = p.discounted_price or p.actual_price or 0
        plans.append(
            {
                "name": p.name,
                "price": float(price),
                "features": {
                    label: bool(getattr(p, field, False))
                    for label, field in PLAN_FEATURES
                },
            }
        )
    if plans:
        return plans
    # No active website plans (e.g. a fresh database): fall back to the plans in MDRT page settings.
    return [
        {
            "name": p["name"],
            "price": float(p["price"]),
            "features": {
                "Digital marketing": bool(p["dm"]),
                "Social media with AI": p["ai"],
                "AI tools": p["at"],
                "No back-office": p["bo"],
            },
        }
        for p in mdrt2027.get_config()["plans"]
    ]


def report_input_links():
    """Registration link and the dynamic "Talk to sales" QR link (same in every report and on the Stall Desk)."""
    from django.urls import reverse

    return {"regUrl": site_url() + reverse("agents:agent_register_step1"),
            "salesQrUrl": site_url() + reverse("qr_link_open", args=[sales_qr().code])}


def report_input(journey):
    """Everything the browser generator needs for one visitor (no translations; those are fetched per language)."""
    from django.urls import reverse

    return {
        "name": journey.name,
        "branch": journey.branch_code,
        "email": journey.email,
        "mobile": journey.mobile,
        "cur": journey.current_club or "No club yet",
        "tgt": journey.target_club,
        "intl": journey.intl_target,
        "avg": journey.avg_fyp,
        "gaps": list(journey.missing or []),
        "plans": live_plans(),
        "regUrl": site_url() + reverse("agents:agent_register_step1"),
        "salesQrUrl": site_url() + reverse("qr_link_open", args=[sales_qr().code]),
        "stall": mdrt2027.get_config()["stall"],
        **mdrt2027.script_data(),
    }


# ── translations ─────────────────────────────────────────────────────────────────────
def get_dict(lang):
    return MdrtReportTranslation.objects.filter(lang=lang).values_list("data", flat=True).first() or {}


def _ask_llm(lang, texts):
    from apps.chatbot.llm_client import call_llm_with_fallback

    from apps.home.services.message_languages import _extract_json

    messages = [
        {
            "role": "system",
            "content": (
                "You translate the text of a printed business planning report for Indian life-insurance agents into "
                f"{LANGUAGE_NAMES[lang]} ({lang}), in that language's usual script. Short, clear, natural wording. "
                "Copy these exactly, untranslated: tokens like {0} {1}, URLs, 'Rs.', 'FYP', 'FYC', 'MDRT', 'COT', 'TOT', "
                "'LIC' and the brand name PadosiAgent. Reply with only a JSON object mapping each input index (as a "
                "string) to its translation."
            ),
        },
        {
            "role": "user",
            "content": json.dumps(
                {str(i): t for i, t in enumerate(texts)}, ensure_ascii=False
            ),
        },
    ]
    response, _provider = call_llm_with_fallback(
        messages, total_deadline=60.0, timeout=45.0, temperature=0.1, max_tokens=6000
    )
    return _extract_json(response.choices[0].message.content) or {}


def _tokens(text):
    return sorted(re.findall(r"\{\d+\}", text))


def translate(lang, templates):
    """Translations for these templates in lang; missing ones are translated (in batches) and saved for next time."""
    if lang == "en" or lang not in LANGUAGE_CODES:
        return {}
    have = get_dict(lang)
    wanted = [
        t
        for t in dict.fromkeys(str(t)[:500] for t in templates if str(t).strip())
        if t not in have
    ]
    for i in range(0, len(wanted), BATCH):
        chunk = wanted[i : i + BATCH]
        try:
            got = _ask_llm(lang, chunk)
        except Exception:
            logger.exception("MDRT report translation failed (%s)", lang)
            break
        for k, src in enumerate(chunk):
            out = got.get(str(k))
            if (
                isinstance(out, str) and out.strip() and _tokens(out) == _tokens(src)
            ):  # a lost {0} would print wrong numbers
                have[src] = out.strip()
        # Save after every batch: a later failure (AI service down, time limit) keeps what was already translated.
        MdrtReportTranslation.objects.update_or_create(lang=lang, defaults={"data": {**get_dict(lang), **have}})
    return {t: have[t] for t in templates if t in have}


def fill(template, lang, *values):
    text = get_dict(lang).get(template, template) if lang != "en" else template
    for i, v in enumerate(values):
        text = text.replace("{%d}" % i, str(v))
    return text


# ── sending ──────────────────────────────────────────────────────────────────────────
def report_folder(journey_id):
    return os.path.join(settings.MEDIA_ROOT, "app", "private", "mdrt_reports", str(journey_id))


def save_pdf(journey, upload, lang):
    """Store the uploaded report under media/app/private (never public), one file per journey and language
    (a resend overwrites it). Returns the path or raises ValueError."""
    if upload.size > MAX_PDF_BYTES:
        raise ValueError("PDF is larger than 25 MB.")
    head = upload.read(5)
    upload.seek(0)
    if head != b"%PDF-":
        raise ValueError("That file is not a PDF.")
    folder = report_folder(journey.pk)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{lang}.pdf")
    with open(path, "wb") as f:
        for chunk in upload.chunks():
            f.write(chunk)
    return path


def send(journey, path, lang, whatsapp=True, email=True, calendar_path=None, english_path=None):
    """Send the saved playbook (and the English copy and calendar when given); returns {"whatsapp": "sent"/error/None, "email": ...} and records it on the journey."""
    from apps.agents.services.brevo import email_service
    from apps.wa_agent_bot.services.message_sender import send_document_message

    first = (journey.name or "").split(" ")[0] or "Agent"
    target = journey.target_club or "MDRT"
    filename = f"Mission2027_Report_{re.sub(r'[^A-Za-z0-9]+', '_', first)}.pdf"
    result = {"whatsapp": None, "email": None}
    if whatsapp:
        if not mdrt2027.MOBILE_RE.match(journey.mobile or ""):
            result["whatsapp"] = "No valid mobile"
        else:
            if english_path:  # the English copy goes first, then the chosen language
                en = send_document_message("91" + journey.mobile, english_path, filename.replace(".pdf", "_English.pdf"),
                                           caption=fill(WA_CAPTION, "en", first, target), category="mdrt2027")
                if not en.get("success"):
                    result["whatsapp_en"] = (en.get("error") or "failed")[:200]
            r = send_document_message(
                "91" + journey.mobile,
                path,
                filename,
                caption=fill(WA_CAPTION, lang, first, target),
                category="mdrt2027",
            )
            result["whatsapp"] = (
                "sent" if r.get("success") else (r.get("error") or "failed")[:200]
            )
            if calendar_path and r.get("success"):
                c = send_document_message("91" + journey.mobile, calendar_path,
                                          f"Mission2027_Client_Calendar_{re.sub(r'[^A-Za-z0-9]+', '_', first)}.pdf",
                                          category="mdrt2027")
                if not c.get("success"):
                    result["whatsapp"] = "sent (calendar failed)"
    if email:
        if not mdrt2027.EMAIL_RE.match(journey.email or ""):
            result["email"] = "No valid email"
        else:
            # Escaped: the name comes from the public form, and translations from an LLM.
            body = html.escape(fill(EMAIL_BODY, lang, journey.name or first, target)).replace("\n", "<br>")
            ok = email_service.send_generic(
                journey.email,
                journey.name or first,
                fill(EMAIL_SUBJECT, lang, first, target),
                f"<div style='font-family:Arial,sans-serif;font-size:15px'>{body}</div>",
                attachment_path=path,
            )
            result["email"] = "sent" if ok else "failed"
    # Only a delivered report counts as sent, so "unsent only" retries the failed ones.
    mdrt2027.record(
        journey,
        journey.last_step or "done",
        "report_sent" if "sent" in result.values() else "report_failed",
        {
            "lang": lang,
            "whatsapp": result["whatsapp"] or "-",
            "mail": result["email"]
            or "-",  # not "email": that key is kept out of the event log
            "file": os.path.basename(path),
            "calendar": os.path.basename(calendar_path) if calendar_path else "-",
            "english": result.get("whatsapp_en", "sent") if english_path and whatsapp and result["whatsapp"] not in (None, "No valid mobile") else "-",
        },
        admin=True,
    )
    return result


def one_pager_pdf(journey):
    """The "Goals & Achievements" 1-pager (English, A4) that sales print at the stall; returns PDF bytes."""
    import io

    from django.template.loader import render_to_string
    from xhtml2pdf import pisa  # imported here: heavy, only PDFs need it

    from apps.agents.services.invoice import get_logo_data_uri, link_callback

    html = render_to_string("pdf/mdrt2027_report.html", {**mdrt2027.report_context(journey), "logo_src": get_logo_data_uri()})
    out = io.BytesIO()
    if pisa.CreatePDF(html, dest=out, link_callback=link_callback, encoding="utf-8").err:
        raise ValueError("Could not build the 1-pager PDF")
    return out.getvalue()
