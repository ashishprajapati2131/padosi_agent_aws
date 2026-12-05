"""Admin → WhatsApp → LIAFI flow → MDRT 2027: every visitor of /LIC/MissionMDRT2027, the funnel and settings."""

import datetime
import json
import logging
import re

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.functions import TruncDate
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.services.spreadsheet_safety import streaming_csv_response
from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.home.models.site_setting import SiteSetting
from apps.home.services.message_languages import LANGUAGE_NAMES, LANGUAGES
from apps.wa_agent_bot.models import MdrtEvent, MdrtJourney
from apps.wa_agent_bot.services import mdrt2027

STEP_KEYS = MdrtJourney.STEP_KEYS
logger = logging.getLogger(__name__)


def _reached(step):
    """Journeys that got at least as far as `step`. Old rows may say "plans" (a removed step after "report")."""
    keys = STEP_KEYS[STEP_KEYS.index(step) :]
    return Q(furthest_step__in=keys + ["plans"] * ("report" in keys))


def _day_start(d):
    # A plain range on created_at (not created_at__date) so the index is used.
    return datetime.datetime.combine(d, datetime.time.min)


def _filtered(request):
    g = request.GET
    qs = MdrtJourney.objects.all()
    if g.get("q"):
        q = g["q"].strip()[:60]
        qs = qs.filter(
            Q(name__icontains=q) | Q(mobile__icontains=q) | Q(email__icontains=q) | Q(branch_code__icontains=q)
        )
    if g.get("step") in STEP_KEYS:
        qs = qs.filter(furthest_step=g["step"])
    if g.get("status") in dict(MdrtJourney.STATUS_CHOICES):
        qs = qs.filter(status=g["status"])
    if g.get("target"):
        qs = qs.filter(target_club=g["target"][:60])
    if g.get("source"):
        qs = qs.filter(source=g["source"][:40])
    if g.get("submitted") == "1":
        qs = qs.exclude(submitted_at=None)
    for key, lookup, days in (("from", "created_at__gte", 0), ("to", "created_at__lt", 1)):
        try:
            day = datetime.date.fromisoformat(g.get(key, ""))
        except ValueError:
            continue
        qs = qs.filter(**{lookup: _day_start(day + datetime.timedelta(days=days))})
    return qs


def _counts(qs, field, limit=12):
    rows = (
        qs.exclude(**{field: ""})
        .values(field)
        .annotate(n=Count("id"))
        .order_by("-n")[:limit]
    )
    top = max([r["n"] for r in rows] or [1])
    return [
        {"label": r[field], "n": r["n"], "pct": round(r["n"] * 100 / top)} for r in rows
    ]


def mdrt_dashboard(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    qs = _filtered(request)
    # One query for every headline number, the funnel and the "missing" tally (no join: it would multiply them).
    stats = qs.aggregate(
        total=Count("id"),
        submitted=Count("submitted_at"),
        whatsapp=Count("id", filter=Q(source="whatsapp")),
        **{f"step_{key}": Count("id", filter=_reached(key)) for key in STEP_KEYS},
        # missing is a JSON list of names from mdrt2027.MISSING; the quotes stop one name matching inside another
        **{f"gap_{i}": Count("id", filter=Q(missing__icontains=json.dumps(m))) for i, m in enumerate(mdrt2027.MISSING)},
    )
    total = stats["total"]
    funnel, prev = [], total
    for key, label in MdrtJourney.STEPS:
        n = stats[f"step_{key}"]
        funnel.append(
            {
                "key": key,
                "label": label,
                "n": n,
                "pct": round(n * 100 / total) if total else 0,
                "drop": prev - n,
            }
        )
        prev = n
    by_drop = _counts(qs.filter(submitted_at=None), "last_step")
    for row in by_drop:
        row["label"] = dict(MdrtJourney.STEPS).get(row["label"], row["label"])
    missing = {m: stats[f"gap_{i}"] for i, m in enumerate(mdrt2027.MISSING) if stats[f"gap_{i}"]}
    top = max(missing.values() or [1])
    since = datetime.date.today() - datetime.timedelta(days=29)
    daily_rows = {
        r["d"]: r
        for r in qs.filter(created_at__gte=_day_start(since))
        .annotate(d=TruncDate("created_at"))
        .values("d")
        .annotate(n=Count("id"), s=Count("submitted_at"))
        .order_by("d")
    }
    days = [since + datetime.timedelta(days=i) for i in range(30)]
    peak = max([r["n"] for r in daily_rows.values()] or [1])
    daily = [
        {
            "d": d,
            "n": (daily_rows.get(d) or {}).get("n", 0),
            "s": (daily_rows.get(d) or {}).get("s", 0),
        }
        for d in days
    ]
    for row in daily:
        row["h"] = round(row["n"] * 100 / peak)
        row["hs"] = round(row["s"] * 100 / peak)

    page = Paginator(qs.select_related("wa_session"), 50).get_page(
        request.GET.get("page")
    )
    params = request.GET.copy()
    params.pop("page", None)
    ctx = {
        "total": total,
        "submitted": stats["submitted"],
        "whatsapp": stats["whatsapp"],
        "wa_received": qs.filter(
            Exists(MdrtEvent.objects.filter(journey=OuterRef("pk"), action="whatsapp_received"))
        ).count(),
        "by_language": [{**r, "label": LANGUAGE_NAMES.get(r["label"], r["label"])} for r in _counts(qs, "language")],
        "conv": round(stats["submitted"] * 100 / total, 1) if total else 0,
        "funnel": funnel,
        "by_target": _counts(qs, "target_club"),
        "by_current": _counts(qs, "current_club"),
        "by_source": _counts(qs, "source"),
        "by_drop": by_drop,
        "missing": sorted(
            (
                {"label": k, "n": v, "pct": round(v * 100 / top)}
                for k, v in missing.items()
            ),
            key=lambda r: -r["n"],
        ),
        "daily": daily,
        "page": page,
        "params": params.urlencode(),
        "steps": MdrtJourney.STEPS,
        "report_langs": LANGUAGES,
        "report_lang_names": LANGUAGE_NAMES,
        "statuses": MdrtJourney.STATUS_CHOICES,
        "targets": mdrt2027.CLUBS[1:],
        "g": request.GET,
        "cfg": mdrt2027.get_config(),
        "callback_default": mdrt2027.callback_number(),
        "stall_image": SiteSetting.get_value(mdrt2027.STALL_IMAGE_SETTING, ""),
        "page_url": mdrt2027.PAGE_PATH,
    }
    return render(request, "admin/whatsapp/mdrt2027.html", ctx)


def mdrt_detail(request, journey_id):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    journey = get_object_or_404(
        MdrtJourney.objects.select_related("wa_session"), pk=journey_id
    )
    if request.method == "POST":
        status = request.POST.get("status", "")
        if status in dict(MdrtJourney.STATUS_CHOICES):
            journey.status = status
        journey.admin_note = request.POST.get("admin_note", "")[:4000]
        journey.save(update_fields=["status", "admin_note", "updated_at"])
        AdminActivityLog.log(
            "mdrt2027_update",
            "MdrtJourney",
            journey.pk,
            details=journey.status,
            request=request,
        )
        messages.success(request, "Saved.")
        return redirect("admin_wa_mdrt2027_detail", journey_id=journey.pk)
    step_labels = dict(MdrtJourney.STEPS)
    reached = {"plans": "report"}.get(journey.furthest_step, journey.furthest_step)  # "plans": removed step
    events = list(journey.events.all()[: mdrt2027.MAX_EVENTS])
    for e in events:
        e.step_label = step_labels.get(e.step, e.step)
    return render(
        request,
        "admin/whatsapp/mdrt2027_detail.html",
        {
            "j": journey,
            "events": events,
            "statuses": MdrtJourney.STATUS_CHOICES,
            "reached": STEP_KEYS.index(reached) if reached in STEP_KEYS else 0,
            "steps": MdrtJourney.STEPS,
            "report_langs": LANGUAGES,
            "report_lang_names": LANGUAGE_NAMES,
        },
    )


def mdrt_export(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    steps = dict(MdrtJourney.STEPS)
    header = [
        "ID",
        "Started",
        "Updated",
        "Source",
        "Name",
        "Mobile",
        "Email",
        "Branch code",
        "Language",
        "Current club",
        "Target club",
        "International",
        "Avg FYP",
        "Customers needed",
        "What's missing",
        "Reached",
        "Last seen at",
        "Submitted",
        "Status",
        "Note",
        "Events",
    ]
    rows = (
        [
            j.pk,
            j.created_at,
            j.updated_at,
            j.source,
            j.name,
            j.mobile,
            j.email,
            j.branch_code,
            j.language,
            j.current_club,
            j.target_club,
            j.intl_target,
            j.avg_fyp,
            j.customers_needed,
            ", ".join(j.missing or []),
            steps.get(j.furthest_step, j.furthest_step),
            steps.get(j.last_step, j.last_step),
            j.submitted_at or "",
            j.get_status_display(),
            j.admin_note,
            j.event_count,
        ]
        for j in _filtered(request).iterator()
    )
    AdminActivityLog.log("mdrt2027_export", "MdrtJourney", 0, request=request)
    return streaming_csv_response(f"mdrt2027-{datetime.date.today()}.csv", header, rows)


@require_POST
def mdrt_settings(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    p = request.POST

    def digits(key):
        return "".join(c for c in p.get(key, "") if c.isdigit())[:15]

    mdrt2027.save_config(
        p.get("enabled") == "on", digits("callback_number"), p.get("stall", "").strip()[:120], digits("sales_number")
    )
    AdminActivityLog.log("mdrt2027_settings", "SiteSetting", 0, request=request)
    messages.success(request, "MDRT 2027 page settings saved.")
    return redirect("admin_wa_mdrt2027")


# ── 121-page playbook + client calendar: the admin's browser draws them (static/js/mdrt_playbook_kit.js), the server translates and sends ──
def _json_admin(request):
    if not _get_admin_from_session(request):
        return JsonResponse({"ok": False, "error": "Login again"}, status=401)
    return None


def mdrt_report_data(request, journey_id):
    """Input for the generator for one visitor who submitted their details."""
    from apps.wa_agent_bot.services import mdrt2027_report

    denied = _json_admin(request)
    if denied:
        return denied
    journey = get_object_or_404(MdrtJourney, pk=journey_id)
    if not journey.target_club or not journey.avg_fyp:
        return JsonResponse({"ok": False, "error": "This visitor did not finish the questions."}, status=400)
    return JsonResponse({"ok": True, "input": mdrt2027_report.report_input(journey)})


MAX_I18N_KEYS = 100


@require_POST
def mdrt_report_i18n(request):
    """{lang, keys:[...]} → translations of those report texts (missing ones are translated now and saved)."""
    from apps.wa_agent_bot.services import mdrt2027_report as rep

    denied = _json_admin(request)
    if denied:
        return denied
    try:
        body = json.loads(request.body[:2_000_000] or b"{}")
    except ValueError:
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)
    if not isinstance(body, dict) or not isinstance(body.get("keys") or [], list):
        return JsonResponse({"ok": False, "error": "Bad JSON"}, status=400)
    lang = str(body.get("lang", ""))
    # The browser sends 80 per request; each new text costs an AI translation call.
    keys = [str(k)[:500] for k in (body.get("keys") or [])[:MAX_I18N_KEYS]] + [rep.WA_CAPTION, rep.EMAIL_SUBJECT, rep.EMAIL_BODY]
    got = rep.translate(lang, keys)
    return JsonResponse({"ok": True, "dict": got, "missing": len([k for k in keys if k not in got]) if lang != "en" else 0})


@require_POST
def mdrt_report_send(request, journey_id):
    """Receives the PDF the browser built, stores it privately, sends it on WhatsApp and/or email."""
    from apps.home.services.message_languages import LANGUAGE_CODES
    from apps.wa_agent_bot.services import mdrt2027_report as rep

    denied = _json_admin(request)
    if denied:
        return denied
    journey = get_object_or_404(MdrtJourney, pk=journey_id)
    lang = request.POST.get("lang", "en")
    if lang not in LANGUAGE_CODES:
        return JsonResponse({"ok": False, "error": "Unknown language"}, status=400)
    upload = request.FILES.get("pdf")
    if not upload:
        return JsonResponse({"ok": False, "error": "No PDF"}, status=400)
    try:
        path = rep.save_pdf(journey, upload, lang)
    except ValueError as e:
        return JsonResponse({"ok": False, "error": str(e)}, status=400)
    english_path = None
    if lang != "en" and request.FILES.get("pdf_en"):
        try:
            english_path = rep.save_pdf(journey, request.FILES["pdf_en"], "en")
        except ValueError as e:
            return JsonResponse({"ok": False, "error": "English report: " + str(e)}, status=400)
    calendar_path = None
    if request.FILES.get("calendar"):
        try:
            calendar_path = rep.save_pdf(journey, request.FILES["calendar"], lang + "-calendar")
        except ValueError as e:
            return JsonResponse({"ok": False, "error": "Calendar: " + str(e)}, status=400)
    result = rep.send(journey, path, lang, whatsapp=request.POST.get("whatsapp") == "1",
                      email=request.POST.get("email") == "1", calendar_path=calendar_path,
                      english_path=english_path)
    AdminActivityLog.log("mdrt2027_report_sent", "MdrtJourney", journey.pk, details=f"{lang} {result}"[:200],
                         request=request)
    return JsonResponse({"ok": True, "result": result})


BULK_MAX_NUMBERS_PER_IP = 20  # more distinct web-form numbers than this from one IP looks scripted


def mdrt_report_queue(request):
    """Ids for bulk sending: visitors who submitted; ?unsent=1 skips those already sent a report."""
    denied = _json_admin(request)
    if denied:
        return denied
    submitted = MdrtJourney.objects.exclude(submitted_at=None).exclude(target_club="")
    qs = submitted
    if request.GET.get("unsent") == "1":
        qs = qs.exclude(events__action="report_sent")
    # Web-form numbers are not verified: skip IPs that typed in many different numbers (a script
    # spraying strangers' numbers), and send once per person. WhatsApp-linked journeys are trusted.
    busy_ips = set(
        submitted.filter(wa_session=None)
        .exclude(ip="")
        .values("ip")
        .annotate(n=Count("mobile", distinct=True))
        .filter(n__gt=BULK_MAX_NUMBERS_PER_IP)
        .values_list("ip", flat=True)
    )
    rows, seen, skipped = [], set(), 0
    for j in qs.order_by("-submitted_at").values("id", "name", "mobile", "ip", "wa_session_id").iterator():
        if j["wa_session_id"] is None and j["ip"] in busy_ips:
            skipped += 1
            continue
        person = j["mobile"] or f"journey-{j['id']}"
        if person in seen:
            continue
        seen.add(person)
        rows.append({"id": j["id"], "name": j["name"], "mobile": j["mobile"]})
        if len(rows) >= 2000:
            break
    rows.reverse()  # oldest first
    return JsonResponse({"ok": True, "rows": rows, "skipped": skipped})


@require_POST
def mdrt_stall_image(request):
    """Upload or remove the picture sent with an auto-reply: POST slot=mdrt_reply1, else Message 2's stall picture."""
    from django.urls import reverse

    from apps.admin_panel.views.wa_bot_admin import _delete_welcome_file, _public_image_reachable, save_bot_picture
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    slot = "mdrt_reply1" if request.POST.get("slot") == "mdrt_reply1" else "mdrt_reply2"
    setting, n = mdrt2027.REPLY_IMAGE_SETTINGS[slot], slot[-1]
    # Uploaded from MDRT page settings or from the auto-reply message on Messages & Keywords.
    back = redirect(reverse("admin_wa_messages") + f"#tpl-{slot}" if request.POST.get("next") == "messages"
                    else reverse("admin_wa_mdrt2027") + "?settings=1")
    old = SiteSetting.get_value(setting, "")
    if request.POST.get("remove"):
        SiteSetting.set_value(setting, "", group="whatsapp")
        _delete_welcome_file(old)
        messages.success(request, f"Picture removed: auto-reply Message {n} is sent as text only.")
        return back
    try:
        url = save_bot_picture(request.FILES.get("stall_image"), "mdrt_stall" if n == "2" else "mdrt_reply1")
    except ValueError as e:
        messages.error(request, str(e))
        return back
    SiteSetting.set_value(setting, url, group="whatsapp")
    _delete_welcome_file(old)
    AdminActivityLog.log("mdrt2027_stall_image", "SiteSetting", 0, details=f"{slot}: {url}"[:200], request=request)
    messages.success(request, f"Picture saved: it goes with auto-reply Message {n}.")
    if not _public_image_reachable(url):
        messages.warning(request, f"The picture did not open as an image at {url}. WhatsApp cannot send it until that link works from outside.")
    return back


def mdrt_one_pager(request, journey_id):
    """Opens the visitor's "Goals & Achievements" 1-pager in the browser, ready to print."""
    from apps.wa_agent_bot.services import mdrt2027_report as rep

    if not _get_admin_from_session(request):
        return redirect("admin_login")
    journey = get_object_or_404(MdrtJourney, pk=journey_id)
    if not journey.target_club or not journey.avg_fyp:
        return HttpResponse("This visitor did not finish the questions, so there is no 1-pager.", status=404,
                            content_type="text/plain; charset=utf-8")
    try:
        pdf = rep.one_pager_pdf(journey)
    except ValueError:
        logger.exception("MDRT 1-pager PDF failed for journey %s", journey.pk)
        return HttpResponse("Could not build the 1-pager PDF. Try again.", status=500,
                            content_type="text/plain; charset=utf-8")
    mdrt2027.record(journey, journey.last_step or "done", "one_pager_opened", {}, admin=True)
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="Goals-Achievements-MDRT-{journey.pk:04d}.pdf"'
    response["Cache-Control"] = "no-store"
    return response


# ── Stall Desk: search a survey visitor, send the playbook (English + their language), present while it builds ──
def mdrt_desk(request):
    from apps.agents.services import growth_plans
    from apps.wa_agent_bot.services import mdrt2027_report as rep

    if not _get_admin_from_session(request):
        return redirect("admin_login")
    # The same plans and partial as /chooseplan/ (active plans, even while the public switch is off).
    plans = growth_plans.add_highlights([p for p in growth_plans.all_plans() if p["active"]])
    rows = growth_plans.comparison_rows(plans)
    data = rep.report_input_links()
    return render(request, "admin/whatsapp/mdrt2027_desk.html", {
        "report_langs": LANGUAGES,
        "report_lang_names": LANGUAGE_NAMES,
        "plans": plans,
        "ai_team": [r for r in rows if r["avatar"]],
        "plan_count": len(plans),
        "growth_plans": plans,
        "growth_rows": rows,
        "growth_money_back_note": growth_plans.get_config()["money_back_note"] if any(p["money_back"] for p in plans) else "",
        "reg_url": data["regUrl"],
        "sales_url": data["salesQrUrl"],
    })


def mdrt_desk_search(request):
    """Submitted visitors matching ?q= (name, mobile, email, branch, MDRT-0042); no event logs."""
    denied = _json_admin(request)
    if denied:
        return denied
    q = request.GET.get("q", "").strip()[:60]
    qs = (
        MdrtJourney.objects.exclude(submitted_at=None)
        .annotate(sent=Exists(MdrtEvent.objects.filter(journey=OuterRef("pk"), action="report_sent")))
        .order_by("-submitted_at")
    )
    if q:
        match = Q(name__icontains=q) | Q(mobile__icontains=q) | Q(email__icontains=q) | Q(branch_code__icontains=q)
        ref = re.fullmatch(r"(?i)(?:mdrt-)?0*(\d{1,8})", q)
        if ref:
            match |= Q(pk=int(ref.group(1)))
        qs = qs.filter(match)
    counts = {"unsent": qs.filter(sent=False).count(), "sent": qs.filter(sent=True).count()}
    if request.GET.get("sent") in ("0", "1"):  # the desk's "Not sent yet" / "Sent" tabs
        qs = qs.filter(sent=request.GET["sent"] == "1")
    rows = []
    for j in qs[:20]:
        ctx = mdrt2027.report_context(j) if j.target_club and j.avg_fyp else {}
        rows.append({
            "id": j.pk, "ref": mdrt2027.ref_code(j), "name": j.name, "branch": j.branch_code, "email": j.email,
            "mobile": j.mobile, "language": j.language or "en", "current": j.current_club, "target": j.target_club,
            "intl": j.intl_target, "linked": bool(j.wa_session_id), "submitted": j.submitted_at.strftime("%d %b, %H:%M"),
            "ready": bool(ctx), "need": ctx.get("need"), "peak_month": ctx.get("peak_month"),
            "regular_month": ctx.get("regular_month"), "goal": ctx.get("goal_fyp"), "seasons": ctx.get("seasons", []),
            "missing": ctx.get("missing", []),
            "sent": j.sent,
        })
    return JsonResponse({"ok": True, "rows": rows, "counts": counts})


@require_POST
def mdrt_desk_mobile(request, journey_id):
    """Save a WhatsApp number typed at the desk for a visitor whose number did not arrive by WhatsApp."""
    denied = _json_admin(request)
    if denied:
        return denied
    journey = get_object_or_404(MdrtJourney, pk=journey_id)
    mobile = "".join(c for c in request.POST.get("mobile", "") if c.isdigit())[-10:]
    if not mdrt2027.MOBILE_RE.match(mobile):
        return JsonResponse({"ok": False, "error": "Enter a valid 10-digit mobile number"}, status=400)
    journey.mobile = mobile
    journey.save(update_fields=["mobile", "updated_at"])
    mdrt2027.record(journey, journey.last_step or "done", "mobile_added_at_desk", {}, admin=True)
    AdminActivityLog.log("mdrt2027_desk_mobile", "MdrtJourney", journey.pk, request=request)
    return JsonResponse({"ok": True, "mobile": mobile})
