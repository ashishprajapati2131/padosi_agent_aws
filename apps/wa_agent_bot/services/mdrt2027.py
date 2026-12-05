"""Mission MDRT 2027 planner: admin settings, the signed WhatsApp link and journey recording.

Public page: apps/wa_agent_bot/mdrt_views.py. Admin: apps/admin_panel/views/mdrt2027_admin.py.
"""

import copy
import datetime
import re
import shutil
from urllib.parse import urlparse

from django.core import signing
from django.db.models import F

from apps.home.models.site_setting import SiteSetting

SETTING = "mdrt2027_config"
SIGN_SALT = "mdrt2027.wa"
PAGE_PATH = "/LIC/MissionMDRT2027"

# Club ladder, lowest first: (name, FYP target or 0 when there is no FYP route, FYC target,
# lives condition (net, in-force) or None). The page and the 70-page report get it as data (script_data()),
# so these figures live only here. Answers outside it are dropped.
CLUB_LADDER = (
    ("BM Club", 0, 37000, (50, 150)),
    ("Distinguished Club", 0, 50000, (40, None)),
    ("DM Club", 0, 63000, (80, 250)),
    ("ZM Club", 0, 147000, (100, 400)),
    ("Chairman’s Club", 0, 210000, (130, 600)),
    ("Galaxy Club", 4000000, 1000000, None),
    ("MDRT", 5210000, 1302500, None),
    ("Corporate Club", 0, 1800000, None),
    ("Elite E", 0, 3500000, None),
    ("COT", 15630000, 3907500, None),
    ("Elite E1", 0, 5000000, None),
    ("Elite E2", 0, 7500000, None),
    ("TOT", 31260000, 7915000, None),
    ("Elite E3", 0, 10000000, None),
)
NO_CLUB = "No club yet"
CLUBS = (NO_CLUB,) + tuple(c[0] for c in CLUB_LADDER)
MISSING = (
    "Digitalization",
    "Digital Marketing",
    "Social Media Branding",
    "Google 1st Page Listing",
    "Easy AI Tools",
    "Regular Training",
    "Daily Business Tools",
    "Daily New Prospects",
    "Customer Impressing Tools",
    "Make Existing Customer your Marketer",
    "After Sales Service Support",
)
INTL = ("", "MDRT", "COT", "TOT")

DEFAULTS = {
    "enabled": True,
    "callback_number": "919898555437",  # the "Claim all Freebies" WhatsApp number; should be the bot's number
    "stall": "",  # where the event stall is, printed on the visitor's stall pass
    "plans": [
        {
            "key": "professional",
            "name": "Professional",
            "price": 14999,
            "dm": 50,
            "ai": False,
            "at": False,
            "bo": False,
            "by": "BM & DM club members",
        },
        {
            "key": "growth",
            "name": "Growth",
            "price": 49999,
            "dm": 80,
            "ai": True,
            "at": False,
            "bo": False,
            "by": "ZM & Chairman’s club members",
        },
        {
            "key": "legacy",
            "name": "Legacy",
            "price": 99999,
            "dm": 100,
            "ai": True,
            "at": True,
            "bo": False,
            "by": "Galaxy & MDRT members",
        },
        {
            "key": "limited",
            "name": "Limited Edition",
            "price": 499999,
            "dm": 100,
            "ai": True,
            "at": True,
            "bo": True,
            "by": "Corporate club & above members",
        },
    ],
}


def get_config():
    """Admin settings merged over the defaults; the four plan slots (keys) never change."""
    saved = SiteSetting.get_value(SETTING, {}) or {}
    cfg = copy.deepcopy(DEFAULTS)
    if isinstance(saved, dict):
        cfg["enabled"] = saved.get("enabled", True) is not False
        cfg["callback_number"] = str(
            saved.get("callback_number") or cfg["callback_number"]
        )[:15]  # empty → default
        cfg["stall"] = str(saved.get("stall") or "")[:120]
        by_key = {
            p.get("key"): p for p in saved.get("plans") or [] if isinstance(p, dict)
        }
        for plan in cfg["plans"]:
            plan.update(
                {
                    k: v
                    for k, v in (by_key.get(plan["key"]) or {}).items()
                    if k in plan and k != "key"
                }
            )
    return cfg


def save_config(enabled, callback_number, plans, stall=""):
    SiteSetting.set_value(
        SETTING,
        {
            "enabled": bool(enabled),
            "callback_number": callback_number,
            "plans": plans,
            "stall": stall,
        },
        group="whatsapp",
    )


def callback_number():
    from . import liafi_flow

    return get_config()["callback_number"] or liafi_flow.contact_numbers()[0]


def plan_by_key(key):
    return next((p for p in get_config()["plans"] if p["key"] == key), None)


# ── WhatsApp link: tags the page URL with the bot session, so the page knows who came ─────────
# The ref prefills the visitor's name, email and mobile, so an old forwarded link stops doing that.
REF_MAX_AGE = 30 * 24 * 3600


def _url_re():
    from .site_url import bot_site_url

    host = (urlparse(bot_site_url()).hostname or "").removeprefix("www.")
    return re.compile(rf"(https?://(?:www\.)?{re.escape(host)}{PAGE_PATH})(?![\w/?#])")


def sign_session(session_id):
    return signing.TimestampSigner(salt=SIGN_SALT).sign(str(session_id))


def session_id_from(ref):
    try:
        return int(
            signing.TimestampSigner(salt=SIGN_SALT).unsign(
                ref or "", max_age=REF_MAX_AGE
            )
        )
    except (signing.BadSignature, ValueError):
        return None


def tag_link(text, session):
    """Add ?r=<signed session id> to the MDRT page link inside a bot message."""
    if not session or not session.pk:
        return text
    return _url_re().sub(lambda m: f"{m.group(1)}?r={sign_session(session.pk)}", text)


# ── Recording ───────────────────────────────────────────────────────────────────────
MAX_EVENTS = 400
TOKEN_RE = re.compile(r"^[A-Za-z0-9]{16,40}$")
MOBILE_RE = re.compile(r"^[6-9]\d{9}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _clean_data(data):
    """Small flat dict of short values: what gets stored with each event."""
    out = {}
    for k, v in list((data or {}).items())[:12]:
        if isinstance(v, (int, float, bool)) or v is None:
            out[str(k)[:30]] = v
        elif isinstance(v, str):
            out[str(k)[:30]] = v[:120]
        elif isinstance(v, list):
            out[str(k)[:30]] = [str(x)[:60] for x in v[:8]]
    return out


def apply_answers(journey, data):
    """Copy the answers the page sends into the journey row, keeping only known values."""
    if data.get("current") in CLUBS:
        journey.current_club = data["current"]
    if data.get("target") in CLUBS:
        journey.target_club = data["target"]
    if data.get("intl") in INTL:
        journey.intl_target = data["intl"]
    if "avg" in data:
        try:
            journey.avg_fyp = max(0, min(int(float(data["avg"])), 100_000_000))
        except (TypeError, ValueError):
            pass
    if isinstance(data.get("missing"), list):
        journey.missing = [m for m in data["missing"] if m in MISSING]
    if "customers" in data:
        try:
            journey.customers_needed = max(0, min(int(data["customers"]), 10_000_000))
        except (TypeError, ValueError):
            pass
    plans = {p["key"]: p for p in get_config()["plans"]}
    if data.get("recommended") in plans:
        journey.recommended_plan = data["recommended"]
    if data.get("plan") in plans:
        journey.chosen_plan = data["plan"]
        journey.plan_price = plans[data["plan"]]["price"]


# Answer keys the page sends with every event, and the journey fields they fill.
ANSWER_KEYS = (
    "current",
    "target",
    "intl",
    "avg",
    "missing",
    "customers",
    "recommended",
    "plan",
)
ANSWER_FIELDS = (
    "current_club",
    "target_club",
    "intl_target",
    "avg_fyp",
    "missing",
    "customers_needed",
    "recommended_plan",
    "chosen_plan",
)


BRANCH_RE = re.compile(r"^[A-Za-z0-9 /-]{2,30}$")
FIELD_TARGETS = {
    "name": "name",
    "mobile": "mobile",
    "email": "email",
    "branch": "branch_code",
    "lang": "language",
}
FIELD_CHECKS = {
    "lang": lambda v: v in _lang_codes(),
    "name": lambda v: 2 <= len(v) <= 120,
    "mobile": lambda v: bool(MOBILE_RE.match(v)),
    "email": lambda v: len(v) <= 190 and bool(EMAIL_RE.match(v)),
    "branch": lambda v: bool(BRANCH_RE.match(v)),
}


FIELD_ERRORS = {
    "name": "Enter your full name",
    "mobile": "Enter a valid 10-digit mobile number",
    "email": "Enter a valid email",
    "branch": "Enter your branch code",
    "lang": "Choose a language",
}


def _lang_codes():
    from apps.home.services.message_languages import LANGUAGE_CODES

    return LANGUAGE_CODES


def ref_code(journey):
    """Short code in the visitor's WhatsApp request; the bot links their number to the journey by it."""
    return "MDRT-%04d" % journey.pk


REF_RE = re.compile(r"\bMDRT-(\d{1,8})\b", re.IGNORECASE)


def contact_errors(name, mobile, email, branch, lang=None):
    """Mobile is optional (the Claim Freebies form has none: the number arrives with their WhatsApp
    message); language is checked only when the form sends one."""
    values = {
        "name": name,
        "mobile": mobile,
        "email": email,
        "branch": branch,
        "lang": lang,
    }
    skip = set()
    if not mobile:
        skip.add("mobile")
    if lang is None:
        skip.add("lang")
    return {
        f: FIELD_ERRORS[f]
        for f, ok in FIELD_CHECKS.items()
        if f not in skip and not ok(values[f])
    }


# Club targets (FYC is 25% of FYP when FYP is not stated).
CLUB_TARGETS = {name: (fyp, fyc) for name, fyp, fyc, _ in CLUB_LADDER}
# Share of the year's customers per month: peak seasons Jan–Mar (tax saving) and Nov–Dec (festive), the same
# split as the page and the playbook (SW in templates/public/mission_mdrt_2027.html).
MONTH_SHARE = [0.12, 0.13, 0.17, 0.04, 0.05, 0.05, 0.05, 0.06, 0.06, 0.07, 0.09, 0.11]
PEAK_MONTHS = (0, 1, 2, 10, 11)
MONTHS = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
]


def script_data():
    """Club ladder, gap names and month split for the page and the report kit scripts."""
    return {
        "clubs": [
            {
                "n": n,
                "fyp": fyp,
                "fyc": fyc,
                "or": 1 if fyp else 0,
                "life": list(life) if life else None,
            }
            for n, fyp, fyc, life in CLUB_LADDER
        ],
        "noClub": NO_CLUB,
        "gaps": list(MISSING),
        "monthShare": MONTH_SHARE,
    }


def report_context(journey):
    """Numbers for the "Goals & Achievements" 1-pager, worked out on the server from the saved answers."""
    import math

    fyp, fyc = CLUB_TARGETS.get(journey.target_club, (0, 0))
    goal = fyp or fyc / 0.25
    need = math.ceil(goal / journey.avg_fyp) if goal and journey.avg_fyp else journey.customers_needed
    cum, months = 0, []
    for i, (name, share) in enumerate(zip(MONTHS, MONTH_SHARE)):
        cum += share
        months.append({"name": name, "customers": math.ceil(need * share), "done": min(100, round(cum * 100)),
                       "peak": i in PEAK_MONTHS})
    peak_month = max(1, max(m["customers"] for m in months))
    regular = [m["customers"] for i, m in enumerate(months) if i not in PEAK_MONTHS]
    regular_month = max(1, math.ceil(sum(regular) / len(regular)))
    daily = [(label, math.ceil(peak_month * k / 22), math.ceil(regular_month * k / 22))
             for label, k in (("Prospects to contact", 20), ("Appointments", 10), ("Pitches", 5),
                              ("Follow-ups", 4), ("Closures", 1))]
    seasons = [(label, sum(months[i]["customers"] for i in idx))
               for label, idx in (("Peak 1 · Jan–Mar", (0, 1, 2)), ("Regular · Apr–Oct", range(3, 10)),
                                  ("Peak 2 · Nov–Dec", (10, 11)))]

    def money(v):
        return f"Rs. {v / 1e7:.2f} Cr" if v >= 1e7 else f"Rs. {v / 1e5:.1f} L" if v >= 1e5 else f"Rs. {v:,.0f}"

    return {"j": journey, "goal_fyp": money(goal), "fyc": money(fyc), "avg": money(journey.avg_fyp), "need": need,
            "peak_month": peak_month, "regular_month": regular_month, "months": months, "daily": daily,
            "seasons": seasons, "missing": list(journey.missing or []), "stall": get_config()["stall"]}


def record(journey, step, action, data, admin=False):
    """Store one event and move the (saved) journey forward. Visitor events stop being logged after
    MAX_EVENTS; admin events (admin=True, e.g. report_sent) are always logged."""
    from apps.wa_agent_bot.models import MdrtEvent, MdrtJourney

    keys = MdrtJourney.STEP_KEYS
    if step not in keys:
        step = journey.last_step or "landing"
    # Only the fields this event changes are written: the page posts several events at once
    # (autofill), and a full save would put back the other requests' values.
    fields = {"last_step", "updated_at", "event_count"}
    if keys.index(step) > keys.index(
        journey.furthest_step if journey.furthest_step in keys else "landing"
    ):
        journey.furthest_step = step
        fields.add("furthest_step")
    journey.last_step = step
    before = {f: getattr(journey, f) for f in ANSWER_FIELDS}
    price = journey.plan_price
    apply_answers(journey, data)
    changed = {
        f: getattr(journey, f)
        for f in ANSWER_FIELDS
        if getattr(journey, f) != before[f]
    }
    fields.update(changed)
    if journey.plan_price != price:
        fields.add("plan_price")
    if action == "submit":
        journey.name = str(data.get("name", ""))[:120]
        if data.get(
            "mobile"
        ):  # keep a number already linked from their WhatsApp message
            journey.mobile = str(data["mobile"])[:15]
        journey.email = str(data.get("email", ""))[:190]
        journey.branch_code = str(data.get("branch", ""))[:30]
        if data.get("lang"):
            journey.language = str(data["lang"])[:10]
        journey.furthest_step = journey.last_step = "done"
        journey.submitted_at = journey.submitted_at or datetime.datetime.now()
        fields.update(
            (
                "name",
                "mobile",
                "email",
                "branch_code",
                "language",
                "furthest_step",
                "submitted_at",
            )
        )
    elif action == "field" and not journey.submitted_at:
        # A form field the visitor filled but has not submitted yet: keep it only when it is valid.
        field, value = data.get("field"), str(data.get("value", "")).strip()
        if field == "branch":
            value = value.upper()
        if field in FIELD_TARGETS and FIELD_CHECKS[field](value):
            setattr(journey, FIELD_TARGETS[field], value)
            fields.add(FIELD_TARGETS[field])
        data = {
            "field": field if field in FIELD_TARGETS else "?"
        }  # the value itself stays out of the event log
    count = (
        journey.event_count + 1
    )  # as loaded: concurrent events may overshoot MAX_EVENTS by a few
    journey.event_count = F("event_count") + 1
    journey.save(update_fields=fields)
    journey.event_count = count
    if admin or count <= MAX_EVENTS:
        extra = {
            k: v
            for k, v in data.items()
            if k not in ANSWER_KEYS and k not in ("mobile", "email")
        }
        MdrtEvent.objects.create(
            journey=journey,
            step=step,
            action=str(action)[:40],
            data=_clean_data({**changed, **extra}),
        )


JOURNEY_RETENTION_DAYS = 90


def prune_abandoned():
    """Delete journeys never submitted, untouched by visitor or admin for JOURNEY_RETENTION_DAYS.
    Background job (apps/agents/services/background_jobs.py); safe to re-run. Returns the number deleted."""
    from apps.wa_agent_bot.models import MdrtJourney

    from .mdrt2027_report import report_folder

    cutoff = datetime.datetime.now() - datetime.timedelta(days=JOURNEY_RETENTION_DAYS)
    stale = MdrtJourney.objects.filter(
        submitted_at=None, status="new", updated_at__lt=cutoff
    )
    deleted = 0
    while True:
        ids = list(stale.values_list("id", flat=True)[:500])
        if not ids:
            return deleted
        MdrtJourney.objects.filter(id__in=ids).delete()
        deleted += len(ids)
        for pk in ids:  # an admin may have sent a report before the visitor submitted
            shutil.rmtree(report_folder(pk), ignore_errors=True)


def claim_from_whatsapp(session, text):
    """A "Claim all Freebies" request sent from the page (carries 'Ref: MDRT-0042'): link the sender's
    WhatsApp number to that visitor's form and return the bot's reply; None when it is not such a message."""
    from apps.wa_agent_bot.models import MdrtJourney

    match = REF_RE.search(text or "")
    if not match:
        return None
    journey = (
        MdrtJourney.objects.filter(pk=int(match.group(1)))
        .exclude(submitted_at=None)
        .first()
    )
    if journey is None:
        return None
    phone = "".join(c for c in session.phone_number if c.isdigit())[-10:]
    if journey.mobile and journey.mobile != phone:
        # Someone else sent this code (e.g. a forwarded message): keep the first number, note it for admin.
        record(journey, "done", "whatsapp_other_number", {}, admin=True)
    else:
        journey.mobile, journey.wa_session = phone, session
        journey.save(update_fields=["mobile", "wa_session", "updated_at"])
        record(journey, "done", "whatsapp_received", {}, admin=True)
    return send_auto_reply(journey, session)


STALL_IMAGE_SETTING = "mdrt2027_stall_image"


def send_auto_reply(journey, session):
    """Message 1 (congratulations) then Message 2 (stall picture + caption), in the visitor's language;
    both editable in Admin → WhatsApp → Messages & Keywords. Returns "" so the webhook sends nothing more."""
    from . import message_templates as mt
    from .message_sender import send_image_message, send_text_message

    lang = journey.language or "en"
    first = (journey.name or "").split(" ")[0] or "Agent"
    phone = session.phone_number
    from ..simulator_views import SIMULATOR_PHONE

    if (
        phone == SIMULATOR_PHONE
    ):  # the admin Web Simulator: show both messages, send nothing
        return (
            mt.render("mdrt_reply1", _lang=lang, name=first)
            + "\n\n"
            + mt.render("mdrt_reply2", _lang=lang)
        )
    one = send_text_message(
        phone,
        mt.render("mdrt_reply1", _lang=lang, name=first),
        category="mdrt2027",
        session=session,
    )
    caption, image = (
        mt.render("mdrt_reply2", _lang=lang),
        SiteSetting.get_value(STALL_IMAGE_SETTING, ""),
    )
    two = (
        send_image_message(phone, image, caption, category="mdrt2027", session=session)
        if image
        else send_text_message(phone, caption, category="mdrt2027", session=session)
    )
    record(
        journey,
        "done",
        "auto_reply_sent",
        {
            "lang": lang,
            "message1": "ok" if one.get("success") else "failed",
            "message2": "ok" if two.get("success") else "failed",
            "picture": bool(image),
        },
        admin=True,
    )
    return ""
