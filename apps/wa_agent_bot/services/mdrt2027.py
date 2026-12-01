"""Mission MDRT 2027 planner: admin settings, the signed WhatsApp link and journey recording.

Public page: apps/wa_agent_bot/mdrt_views.py. Admin: apps/admin_panel/views/mdrt2027_admin.py.
"""

import copy
import datetime
import re

from django.core import signing

from apps.home.models.site_setting import SiteSetting

SETTING = "mdrt2027_config"
SIGN_SALT = "mdrt2027.wa"
PAGE_PATH = "/LIC/MissionMDRT2027"

# Club names the page offers (same list as the page's JS); answers outside it are dropped.
CLUBS = (
    "No club yet",
    "BM Club",
    "Distinguished Club",
    "DM Club",
    "ZM Club",
    "Chairman’s Club",
    "Galaxy Club",
    "MDRT",
    "Corporate Club",
    "Elite E",
    "COT",
    "Elite E1",
    "Elite E2",
    "TOT",
    "Elite E3",
)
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
    "callback_number": "",  # empty → LIAFI sales number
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
        cfg["callback_number"] = str(saved.get("callback_number") or "")[:15]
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
        {"enabled": bool(enabled), "callback_number": callback_number, "plans": plans, "stall": stall},
        group="whatsapp",
    )


def callback_number():
    from . import liafi_flow

    return get_config()["callback_number"] or liafi_flow.contact_numbers()[0]


def plan_by_key(key):
    return next((p for p in get_config()["plans"] if p["key"] == key), None)


# ── WhatsApp link: tags the page URL with the bot session, so the page knows who came ─────────
_URL_RE = re.compile(
    r"(https?://(?:www\.)?padosiagent\.com/LIC/MissionMDRT2027)(?![\w/?#])"
)


def sign_session(session_id):
    return signing.Signer(salt=SIGN_SALT).sign(str(session_id))


def session_id_from(ref):
    try:
        return int(signing.Signer(salt=SIGN_SALT).unsign(ref or ""))
    except (signing.BadSignature, ValueError):
        return None


def tag_link(text, session):
    """Add ?r=<signed session id> to the MDRT page link inside a bot message."""
    if not session or not session.pk:
        return text
    return _URL_RE.sub(lambda m: f"{m.group(1)}?r={sign_session(session.pk)}", text)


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
ANSWER_KEYS = ("current", "target", "intl", "avg", "missing", "customers", "recommended", "plan")
ANSWER_FIELDS = ("current_club", "target_club", "intl_target", "avg_fyp", "missing", "customers_needed",
                 "recommended_plan", "chosen_plan")


BRANCH_RE = re.compile(r"^[A-Za-z0-9 /-]{2,30}$")
FIELD_TARGETS = {"name": "name", "mobile": "mobile", "email": "email", "branch": "branch_code"}
FIELD_CHECKS = {
    "name": lambda v: 2 <= len(v) <= 120,
    "mobile": lambda v: bool(MOBILE_RE.match(v)),
    "email": lambda v: len(v) <= 190 and bool(EMAIL_RE.match(v)),
    "branch": lambda v: bool(BRANCH_RE.match(v)),
}


def contact_errors(name, mobile, email, branch):
    errors = {}
    if not (2 <= len(name) <= 120):
        errors["name"] = "Enter your full name"
    if not (len(email) <= 190 and EMAIL_RE.match(email)):
        errors["email"] = "Enter a valid email"
    if not BRANCH_RE.match(branch):
        errors["branch"] = "Enter your branch code"
    if not MOBILE_RE.match(mobile):
        errors["mobile"] = "Enter a valid 10-digit mobile number"
    return errors


# Club targets, same figures as the page (FYC is 25% of FYP when FYP is not stated).
CLUB_TARGETS = {
    "BM Club": (0, 37000), "Distinguished Club": (0, 50000), "DM Club": (0, 63000), "ZM Club": (0, 147000),
    "Chairman’s Club": (0, 210000), "Galaxy Club": (4000000, 1000000), "MDRT": (5210000, 1302500),
    "Corporate Club": (0, 1800000), "Elite E": (0, 3500000), "COT": (15630000, 3907500), "Elite E1": (0, 5000000),
    "Elite E2": (0, 7500000), "TOT": (31260000, 7915000), "Elite E3": (0, 10000000),
}
# Share of the year's customers per month: a Jan–Mar sprint (50%), then even.
MONTH_SHARE = [0.15, 0.17, 0.18] + [0.5 / 9] * 9
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def report_context(journey):
    """Numbers for the 1-page PDF, worked out again on the server from the saved answers."""
    import math

    fyp, fyc = CLUB_TARGETS.get(journey.target_club, (0, 0))
    goal = fyp or fyc / 0.25
    need = math.ceil(goal / journey.avg_fyp) if goal and journey.avg_fyp else journey.customers_needed
    per_month = max(1, math.ceil(need / 12))
    cum, months = 0, []
    for name, share in zip(MONTHS, MONTH_SHARE):
        cum += share
        months.append({"name": name, "customers": math.ceil(need * share), "done": min(100, round(cum * 100))})
    daily = [(label, math.ceil(per_month * k / 22)) for label, k in
             (("Prospects to contact", 20), ("Appointments", 10), ("Pitches", 5), ("Follow-ups", 4), ("Closures", 1))]
    def money(v):
        return f"Rs. {v / 1e7:.2f} Cr" if v >= 1e7 else f"Rs. {v / 1e5:.1f} L" if v >= 1e5 else f"Rs. {v:,.0f}"

    return {"j": journey, "goal_fyp": money(goal), "fyc": money(fyc), "avg": money(journey.avg_fyp), "need": need, "per_month": per_month,
            "per_day": math.ceil(per_month / 22), "sprint": math.ceil(need * 0.5), "months": months, "daily": daily,
            "stall": get_config()["stall"]}


def record(journey, step, action, data):
    """Store one event and move the journey forward. Caller saves nothing; this saves both."""
    from apps.wa_agent_bot.models import MdrtEvent, MdrtJourney

    keys = MdrtJourney.STEP_KEYS
    if step not in keys:
        step = journey.last_step or "landing"
    if keys.index(step) > keys.index(
        journey.furthest_step if journey.furthest_step in keys else "landing"
    ):
        journey.furthest_step = step
    journey.last_step = step
    before = {f: getattr(journey, f) for f in ANSWER_FIELDS}
    apply_answers(journey, data)
    changed = {f: getattr(journey, f) for f in ANSWER_FIELDS if getattr(journey, f) != before[f]}
    journey.event_count += 1
    if action == "submit":
        journey.name = str(data.get("name", ""))[:120]
        journey.mobile = str(data.get("mobile", ""))[:15]
        journey.email = str(data.get("email", ""))[:190]
        journey.branch_code = str(data.get("branch", ""))[:30]
        journey.furthest_step = journey.last_step = "done"
        journey.submitted_at = journey.submitted_at or datetime.datetime.now()
    elif action == "field" and not journey.submitted_at:
        # A form field the visitor filled but has not submitted yet: keep it only when it is valid.
        field, value = data.get("field"), str(data.get("value", "")).strip()
        if field == "branch":
            value = value.upper()
        if field in FIELD_TARGETS and FIELD_CHECKS[field](value):
            setattr(journey, FIELD_TARGETS[field], value)
        data = {"field": field if field in FIELD_TARGETS else "?"}  # the value itself stays out of the event log
    journey.save()
    if journey.event_count <= MAX_EVENTS:
        extra = {k: v for k, v in data.items() if k not in ANSWER_KEYS and k not in ("mobile", "email")}
        MdrtEvent.objects.create(
            journey=journey, step=step, action=str(action)[:40], data=_clean_data({**changed, **extra})
        )
