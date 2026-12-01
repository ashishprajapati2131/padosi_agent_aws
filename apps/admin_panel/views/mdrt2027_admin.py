"""Admin → WhatsApp → LIAFI flow → MDRT 2027: every visitor of /LIC/MissionMDRT2027, the funnel and settings."""

import datetime

from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.db.models.functions import TruncDate
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.parsing import parse_int
from apps.admin_panel.services.spreadsheet_safety import streaming_csv_response
from apps.admin_panel.views.dashboard import _get_admin_from_session
from apps.wa_agent_bot.models import MdrtJourney
from apps.wa_agent_bot.services import mdrt2027

STEP_KEYS = MdrtJourney.STEP_KEYS


def _reached(qs, step):
    """Journeys that got at least as far as `step`."""
    return qs.filter(furthest_step__in=STEP_KEYS[STEP_KEYS.index(step) :])


def _filtered(request):
    g = request.GET
    qs = MdrtJourney.objects.all()
    if g.get("q"):
        q = g["q"].strip()[:60]
        code = q.upper().removeprefix("MDRT-").lstrip("0")  # stall pass code MDRT-0042 → id 42
        match = Q(name__icontains=q) | Q(mobile__icontains=q) | Q(email__icontains=q)
        if code.isdigit():
            match |= Q(pk=int(code))
        qs = qs.filter(match)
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
    for key, lookup in (
        ("from", "created_at__date__gte"),
        ("to", "created_at__date__lte"),
    ):
        try:
            qs = qs.filter(**{lookup: datetime.date.fromisoformat(g.get(key, ""))})
        except ValueError:
            pass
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
    total = qs.count()
    funnel, prev = [], total
    for key, label in MdrtJourney.STEPS:
        n = _reached(qs, key).count()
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
    submitted = qs.exclude(submitted_at=None)
    chosen = _counts(qs, "recommended_plan")
    for row in chosen:
        row["label"] = plans.get(row["label"], row["label"])
    by_drop = _counts(qs.filter(submitted_at=None), "last_step")
    for row in by_drop:
        row["label"] = dict(MdrtJourney.STEPS).get(row["label"], row["label"])
    missing = {}
    for items in qs.values_list("missing", flat=True):
        for m in items or []:
            missing[m] = missing.get(m, 0) + 1
    top = max(missing.values() or [1])
    since = datetime.date.today() - datetime.timedelta(days=29)
    daily_rows = {
        r["d"]: r
        for r in qs.filter(created_at__date__gte=since)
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
        "submitted": submitted.count(),
        "pipeline": submitted.aggregate(v=Sum("plan_price"))["v"] or 0,
        "whatsapp": qs.filter(source="whatsapp").count(),
        "conv": round(submitted.count() * 100 / total, 1) if total else 0,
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
