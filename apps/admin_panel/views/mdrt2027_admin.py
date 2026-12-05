"""Admin → WhatsApp → LIAFI flow → MDRT 2027: every visitor of /LIC/MissionMDRT2027, the funnel and settings."""

import datetime
import json

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.parsing import parse_int
from apps.admin_panel.services.spreadsheet_safety import streaming_csv_response
from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.home.services.message_languages import LANGUAGE_NAMES, LANGUAGES
from apps.wa_agent_bot.models import MdrtJourney
from apps.wa_agent_bot.services import mdrt2027

STEP_KEYS = MdrtJourney.STEP_KEYS


def _reached(step):
    """Journeys that got at least as far as `step`."""
    return Q(furthest_step__in=STEP_KEYS[STEP_KEYS.index(step) :])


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
    if g.get("plan"):
        qs = qs.filter(chosen_plan=g["plan"][:40])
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
    # One query for every headline number, the funnel and the "missing" tally.
    stats = qs.aggregate(
        total=Count("id"),
        submitted=Count("submitted_at"),
        pipeline=Sum("plan_price", filter=Q(submitted_at__isnull=False)),
        whatsapp=Count("id", filter=Q(source="whatsapp")),
        wa_received=Count("id", filter=Q(events__action="whatsapp_received"), distinct=True),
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
    plans = {p["key"]: p["name"] for p in mdrt2027.get_config()["plans"]}
    chosen = _counts(qs, "recommended_plan")
    for row in chosen:
        row["label"] = plans.get(row["label"], row["label"])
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
    for j in page:
        j.plan_name = plans.get(j.recommended_plan, j.recommended_plan)
    params = request.GET.copy()
    params.pop("page", None)
    ctx = {
        "total": total,
        "submitted": stats["submitted"],
        "pipeline": stats["pipeline"] or 0,
        "whatsapp": stats["whatsapp"],
        "wa_received": stats["wa_received"],
        "by_language": [{**r, "label": LANGUAGE_NAMES.get(r["label"], r["label"])} for r in _counts(qs, "language")],
        "conv": round(stats["submitted"] * 100 / total, 1) if total else 0,
        "funnel": funnel,
        "by_target": _counts(qs, "target_club"),
        "by_current": _counts(qs, "current_club"),
        "by_plan": chosen,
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
        "statuses": MdrtJourney.STATUS_CHOICES,
        "plans": plans,
        "targets": mdrt2027.CLUBS[1:],
        "g": request.GET,
        "cfg": mdrt2027.get_config(),
        "callback_default": mdrt2027.callback_number(),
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
    plans = {p["key"]: p["name"] for p in mdrt2027.get_config()["plans"]}
    step_labels = dict(MdrtJourney.STEPS)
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
            "recommended_name": plans.get(
                journey.recommended_plan, journey.recommended_plan
            ),
            "chosen_name": plans.get(journey.chosen_plan, journey.chosen_plan),
            "reached": STEP_KEYS.index(journey.furthest_step)
            if journey.furthest_step in STEP_KEYS
            else 0,
            "steps": MdrtJourney.STEPS,
            "report_langs": LANGUAGES,
        },
    )


def mdrt_export(request):
    if not _get_admin_from_session(request):
        return redirect("admin_login")
    plans = {p["key"]: p["name"] for p in mdrt2027.get_config()["plans"]}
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
        "Recommended plan",
        "Chosen plan",
        "Plan price",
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
            plans.get(j.recommended_plan, j.recommended_plan),
            plans.get(j.chosen_plan, j.chosen_plan),
            j.plan_price,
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
    plans = []
    for plan in mdrt2027.get_config()["plans"]:
        k = plan["key"]
        plans.append(
            {
                "key": k,
                "name": (p.get(f"{k}_name") or plan["name"]).strip()[:40],
                "price": max(
                    0, min(parse_int(p.get(f"{k}_price"), plan["price"]), 100_000_000)
                ),
                "dm": max(0, min(parse_int(p.get(f"{k}_dm"), plan["dm"]), 100)),
                "ai": p.get(f"{k}_ai") == "on",
                "at": p.get(f"{k}_at") == "on",
                "bo": p.get(f"{k}_bo") == "on",
                "by": (p.get(f"{k}_by") or "").strip()[:80],
            }
        )
    number = "".join(c for c in p.get("callback_number", "") if c.isdigit())[:15]
    mdrt2027.save_config(p.get("enabled") == "on", number, plans, p.get("stall", "").strip()[:120])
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
    calendar_path = None
    if request.FILES.get("calendar"):
        try:
            calendar_path = rep.save_pdf(journey, request.FILES["calendar"], lang + "-calendar")
        except ValueError as e:
            return JsonResponse({"ok": False, "error": "Calendar: " + str(e)}, status=400)
    result = rep.send(journey, path, lang, whatsapp=request.POST.get("whatsapp") == "1",
                      email=request.POST.get("email") == "1", calendar_path=calendar_path)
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
