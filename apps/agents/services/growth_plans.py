"""
Digital Growth Plans (Starter ₹4,999 … Limited Edition ₹4,99,999).

Admin switches them on in Admin → Content → Growth Plans (SiteSetting
'growth_plans_config'). While the master switch is off, or every plan is off,
/chooseplan/ shows the classic Starter/Professional plans unchanged.

Each growth plan rides on an existing base tier (agent.plan_type = starter or
professional), so all the old plan checks keep working. What the agent bought
is stored on AgentSubscription.growth_plan; its features are read live from
the config, so an admin toggle applies to every buyer at once.
"""

import logging
import re

logger = logging.getLogger(__name__)

SETTING_KEY = "growth_plans_config"
GROWTH_PREFIX = "gp_"

# Order label stored in subscription.selected_plan (unique: no classic plan ever used these
# names, so invoices can tell a growth order from its label). It must contain the base tier word:
# _order_plan_slug(), invoices, finance and photo limits read the tier from this text.
PLANS = (
    # Freemium: no payment, never expires, never listed in Find Agents. Its label must parse to
    # free_trial (feature_unlock.plan_slug_from_name), never to a paid tier.
    {
        "slug": "gp_free",
        "name": "Digital ID Only",
        "base": "free_trial",
        "order_label": "Digital ID Only (Free)",
        "price": 0,
        "tagline": "Your free profile page and digital card",
        "badge": "",
    },
    {
        "slug": "gp_starter",
        "name": "Starter",
        "base": "starter",
        "order_label": "Starter Growth Plan",
        "price": 4999,
        "tagline": "Get online and get found",
        "badge": "",
    },
    {
        "slug": "gp_professional",
        "name": "Professional",
        "base": "professional",
        "order_label": "Professional Growth Plan",
        "price": 14999,
        "tagline": "Personal marketing and AI assistant",
        "badge": "",
    },
    {
        "slug": "gp_growth",
        "name": "Growth",
        "base": "professional",
        "order_label": "Growth Plan (Professional)",
        "price": 49999,
        "tagline": "Your AI team starts working for you",
        "badge": "",
    },
    {
        "slug": "gp_legacy",
        "name": "Legacy",
        "base": "professional",
        "order_label": "Legacy Plan (Professional)",
        "price": 99999,
        "tagline": "Daily leads and more calling minutes",
        "badge": "",
    },
    {
        "slug": "gp_limited",
        "name": "Limited Edition",
        "base": "professional",
        "order_label": "Limited Edition Plan (Professional)",
        "price": 499999,
        "tagline": "Everything, plus the secret 1% tools",
        "badge": "",
    },
)
# Plans sold with the "MoneyBack Guarantee*" badge by default (admin can change it per plan).
MONEY_BACK_DEFAULT = ("gp_growth", "gp_legacy", "gp_limited")
MONEY_BACK_NOTE = (
    "*MoneyBack Guarantee is applicable if Verified Leads <25 in Growth, "
    "<50 in Legacy & Limited Edition in 6 months."
)
FREE_SLUG = "gp_free"
PLAN_BY_SLUG = {p["slug"]: p for p in PLANS}
SLUG_BY_ORDER_LABEL = {p["order_label"].lower(): p["slug"] for p in PLANS}

# kind: 'bool' (✓/–), 'grade' (– / A / A+ / A++), 'number' (0 = not included).
# unit is shown after a number value. unlocks = existing dashboard feature slugs turned on.
CATEGORIES = (
    (
        "digitalization",
        "Digitalization",
        "Build your digital identity",
        "fa-solid fa-laptop",
        "blue",
    ),
    (
        "marketing",
        "Digital Marketing",
        "Get more local customers",
        "fa-solid fa-bullhorn",
        "red",
    ),
    ("branding", "Branding", "Rank higher & build trust", "fa-solid fa-award", "sky"),
    ("social", "Social Media", "Set up, engage & get leads", "fa-brands fa-youtube", "purple"),
    ("tools", "Business Tools", "Manage, plan & grow", "fa-solid fa-calendar-days", "orange"),
    (
        "ai_team",
        "AI Team & Tools",
        "Automate, save time & scale faster",
        "fa-solid fa-robot",
        "green",
    ),
    (
        "secret",
        "Secret 1% Tools",
        "Exclusive high-impact growth tools",
        "fa-solid fa-lock",
        "white",
    ),
)
CATEGORY_BY_KEY = {c[0]: c for c in CATEGORIES}
FEATURE_KINDS = ("bool", "grade", "number")

FEATURES = (
    {
        "key": "website",
        "cat": "digitalization",
        "kind": "bool",
        "icon": "fa-solid fa-display",
        "label": "Professional Website",
        "hint": "Self controlled",
        "unlocks": (
            "public_profile",
            "view_public_profile",
            "agent_directory_visibility",
        ),
    },
    {
        "key": "digital_card",
        "cat": "digitalization",
        "kind": "bool",
        "icon": "fa-regular fa-address-card",
        "label": "Live Digital Card",
        "hint": "Share your card anywhere",
        "unlocks": ("qr_codes", "qr_poster_download"),
    },
    {
        "key": "general_marketing",
        "cat": "marketing",
        "kind": "bool",
        "icon": "fa-solid fa-bullseye",
        "label": "General Digital Marketing",
        "hint": "Mass reach & awareness",
    },
    {
        "key": "personal_marketing",
        "cat": "marketing",
        "kind": "grade",
        "icon": "fa-regular fa-user",
        "label": "Personalized Digital Marketing",
        "hint": "Local, targeted & high conversion",
    },
    {
        "key": "profile_visitors",
        "cat": "marketing",
        "kind": "number",
        "unit": "",
        "icon": "fa-solid fa-users",
        "label": "Guaranteed Profile Visitors",
        "hint": "Visitors to your profile in the plan year",
        "highlight": True,
    },
    {
        "key": "google_rank",
        "cat": "branding",
        "kind": "bool",
        "icon": "fa-brands fa-google",
        "label": "Google 1st Page Rank",
        "hint": "Your business on top",
        "unlocks": ("visibility_seo", "visibility_priority_ranking"),
    },
    {
        "key": "ai_visibility",
        "cat": "branding",
        "kind": "bool",
        "icon": "fa-solid fa-microchip",
        "label": "AI Visibility (ChatGPT, Gemini)",
        "hint": "Get discovered in AI search",
        "unlocks": ("visibility_aio", "visibility_geo"),
    },
    {
        "key": "social_setup",
        "cat": "social",
        "kind": "bool",
        "icon": "fa-solid fa-share-nodes",
        "label": "Social Media Setup",
        "hint": "Facebook, Instagram, LinkedIn, YouTube, Google",
    },
    {
        "key": "reputation",
        "cat": "social",
        "kind": "bool",
        "icon": "fa-regular fa-star",
        "label": "Reputation Management",
        "hint": "Reviews, ratings & trust",
        "unlocks": ("view_reviews",),
    },
    {
        "key": "lead_manager",
        "cat": "tools",
        "kind": "bool",
        "icon": "fa-solid fa-users",
        "label": "Lead Manager",
        "hint": "Capture, track & convert leads",
        "unlocks": ("lead_management", "receive_leads", "lead_preferences"),
    },
    {
        "key": "business_tools",
        "cat": "tools",
        "kind": "bool",
        "icon": "fa-regular fa-calendar",
        "label": "Daily Business Tools",
        "hint": "Reminders, follow-ups, templates",
    },
    {
        "key": "business_planner",
        "cat": "tools",
        "kind": "bool",
        "icon": "fa-regular fa-calendar-check",
        "label": "Daily Business Planner",
        "hint": "Goals, activities & performance",
    },
    {
        "key": "kriti",
        "cat": "ai_team",
        "kind": "bool",
        "icon": "fa-brands fa-google",
        "agent": "kriti",
        "label": "Kriti – Google AI Assistant",
        "hint": "Create, plan, write & analyze",
    },
    {
        "key": "vaani",
        "cat": "ai_team",
        "kind": "number",
        "unit": "Minutes",
        "icon": "fa-solid fa-headset",
        "agent": "vaani",
        "label": "Vaani – AI Telecaller",
        "hint": "Automated, intelligent calling",
    },
    {
        "key": "saarthi",
        "cat": "ai_team",
        "kind": "bool",
        "icon": "fa-brands fa-whatsapp",
        "agent": "saarthi",
        "label": "Saarthi – WhatsApp AI",
        "hint": "Auto replies, lead capture & follow-up",
    },
    {
        "key": "meera",
        "cat": "ai_team",
        "kind": "bool",
        "icon": "fa-brands fa-instagram",
        "agent": "meera",
        "label": "Meera – Social Media Manager",
        "hint": "Content, posting, engagement & growth",
    },
    {
        "key": "arjun",
        "cat": "ai_team",
        "kind": "number",
        "unit": "Daily",
        "icon": "fa-solid fa-crosshairs",
        "agent": "arjun",
        "label": "Arjun – Sales Lead Generation",
        "hint": "Daily unique leads, nearby",
    },
    {
        "key": "secret_tools",
        "cat": "secret",
        "kind": "bool",
        "icon": "fa-solid fa-lock",
        "label": "Secret 1% Tools",
        "hint": "Exclusive high-impact growth tools",
    },
)
FEATURE_BY_KEY = {f["key"]: f for f in FEATURES}
# Admin-editable wording of a feature, with max lengths.
FEATURE_TEXT_LIMITS = (("label", 80), ("hint", 120), ("unit", 24))
# Features the admin adds get a generated key like cf_1a2b3c4d; it never clashes with a built-in.
CUSTOM_PREFIX = "cf_"
CUSTOM_KEY_RE = re.compile(r"cf_[a-z0-9]{6,16}")
MAX_CUSTOM_FEATURES = 40
GRADES = ("", "A", "A+", "A++")

# Defaults = the PadosiAgent "Digital Growth Plans" table, column by column
# (Digital ID Only, Starter, Professional, Growth, Legacy, Limited Edition).
_Y, _N = True, False
_DEFAULT_MATRIX = {
    "website": (_Y, _Y, _Y, _Y, _Y, _Y),
    "digital_card": (_Y, _Y, _Y, _Y, _Y, _Y),
    "general_marketing": (_N, _Y, _Y, _Y, _Y, _Y),
    "personal_marketing": ("", "", "A", "A+", "A++", "A++"),
    "profile_visitors": (0, 0, 1000, 4500, 10000, 75000),
    "google_rank": (_N, _Y, _Y, _Y, _Y, _Y),
    "ai_visibility": (_N, _N, _Y, _Y, _Y, _Y),
    "social_setup": (_N, _N, _Y, _Y, _Y, _Y),
    "reputation": (_N, _N, _Y, _Y, _Y, _Y),
    "lead_manager": (_N, _Y, _Y, _Y, _Y, _Y),
    "business_tools": (_Y, _Y, _Y, _Y, _Y, _Y),
    "business_planner": (_Y, _Y, _Y, _Y, _Y, _Y),
    "kriti": (_N, _N, _Y, _Y, _Y, _Y),
    "vaani": (0, 0, 0, 3000, 7500, 15000),
    "saarthi": (_N, _N, _N, _Y, _Y, _Y),
    "meera": (_N, _N, _N, _Y, _Y, _Y),
    "arjun": (0, 0, 0, 0, 50, 300),
    "secret_tools": (_N, _N, _N, _N, _N, _Y),
}

MAX_PRICE = (
    1000000  # ₹10 lakh base: well above the top plan, stops a typo like 49999900
)
MAX_NUMBER = 1000000


def default_config():
    plans = {}
    for i, p in enumerate(PLANS):
        plans[p["slug"]] = {
            "active": True,
            "price": p["price"],
            "tagline": p["tagline"],
            "badge": p["badge"],
            "money_back": p["slug"] in MONEY_BACK_DEFAULT,
            "features": {key: col[i] for key, col in _DEFAULT_MATRIX.items()},
        }
    return {
        "enabled": False,
        "money_back_note": MONEY_BACK_NOTE,
        "plans": plans,
        "labels": {},  # built-in key -> {label/hint/unit the admin changed}
        "custom_features": [],  # [{key, cat, kind, label, hint, unit}] added by the admin
    }


def clean_value(feature, value):
    """Coerce one feature value to its kind (bad input → 'not included')."""
    kind = feature["kind"]
    if kind == "bool":
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "on", "yes")
        return bool(value)
    if kind == "grade":
        value = str(value or "").strip().upper()
        return value if value in GRADES else ""
    try:
        number = int(float(value or 0))
    except (TypeError, ValueError):
        return 0
    return max(0, min(number, MAX_NUMBER))


def _texts(raw):
    """Admin-typed feature wording, trimmed. A blank label is dropped, so the default stays."""
    texts = {}
    if isinstance(raw, dict):
        for field, limit in FEATURE_TEXT_LIMITS:
            if field in raw:
                texts[field] = str(raw[field] or "").strip()[:limit]
    if not texts.get("label"):
        texts.pop("label", None)
    return texts


def _sanitize_features(config, raw):
    raw_labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
    for key, value in raw_labels.items():
        texts = _texts(value)
        if key in FEATURE_BY_KEY and texts:
            config["labels"][key] = texts
    raw_custom = raw.get("custom_features")
    seen = set()
    for item in raw_custom if isinstance(raw_custom, list) else []:
        if len(config["custom_features"]) >= MAX_CUSTOM_FEATURES:
            break
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "")
        texts = _texts(item)
        if (
            not CUSTOM_KEY_RE.fullmatch(key)
            or key in seen
            or item.get("cat") not in CATEGORY_BY_KEY
            or item.get("kind") not in FEATURE_KINDS
            or "label" not in texts
        ):
            continue
        seen.add(key)
        config["custom_features"].append(
            {"key": key, "cat": item["cat"], "kind": item["kind"], **texts}
        )


def feature_list(config=None):
    """Every feature in table order, with the admin's wording.

    Built-ins first within each category, then the admin's own features of that category.
    """
    config = config or get_config()
    features = [{**f, **config["labels"].get(f["key"], {})} for f in FEATURES]
    for custom in config["custom_features"]:
        features.append(
            {**custom, "icon": CATEGORY_BY_KEY[custom["cat"]][3], "custom": True}
        )
    order = {c[0]: i for i, c in enumerate(CATEGORIES)}
    features.sort(key=lambda f: order[f["cat"]])  # stable: keeps the order inside a category
    return features


def sanitize_config(raw):
    """Merge a stored/posted config onto the defaults; unknown keys are dropped."""
    config = default_config()
    if not isinstance(raw, dict):
        return config
    config["enabled"] = bool(raw.get("enabled"))
    if "money_back_note" in raw:
        config["money_back_note"] = str(raw.get("money_back_note") or "").strip()[:300]
    _sanitize_features(config, raw)
    features = feature_list(config)
    for plan in config["plans"].values():
        for feature in features:
            plan["features"].setdefault(feature["key"], clean_value(feature, None))
    raw_plans = raw.get("plans") if isinstance(raw.get("plans"), dict) else {}
    for slug, plan in config["plans"].items():
        saved = raw_plans.get(slug)
        if not isinstance(saved, dict):
            continue
        plan["active"] = bool(saved.get("active", plan["active"]))
        plan["money_back"] = bool(saved.get("money_back", plan["money_back"]))
        try:
            price = int(float(saved.get("price", plan["price"])))
        except (TypeError, ValueError):
            price = plan["price"]
        if slug == FREE_SLUG:
            plan["money_back"] = False  # the free plan never has a price or a refund
        elif 1 <= price <= MAX_PRICE:
            plan["price"] = price
        for field, limit in (("tagline", 80), ("badge", 24)):
            if field in saved:
                plan[field] = str(saved.get(field) or "").strip()[:limit]
        saved_features = (
            saved.get("features") if isinstance(saved.get("features"), dict) else {}
        )
        for feature in features:
            if feature["key"] in saved_features:
                plan["features"][feature["key"]] = clean_value(
                    feature, saved_features[feature["key"]]
                )
    return config


def get_config():
    from apps.home.models import SiteSetting

    try:
        raw = SiteSetting.get_value(SETTING_KEY, None)
    except Exception:
        logger.exception("growth_plans_config could not be read; growth plans stay off")
        raw = None
    return sanitize_config(raw)


def save_config(config):
    from apps.home.models import SiteSetting

    SiteSetting.set_value(SETTING_KEY, sanitize_config(config), "pricing")


def is_growth_slug(value):
    return str(value or "").strip().lower().startswith(GROWTH_PREFIX)


def gst_total(price):
    """Base → (gst, total) the same way checkout charges it (18% GST, rounded rupee total)."""
    from apps.agents.views.registration_pricing import _gst_bundle_from_base

    _, gst, total = _gst_bundle_from_base(price)
    return gst, total


def inr(amount):
    """Indian digit grouping: 499999 -> '4,99,999'."""
    digits = str(int(amount))
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join(groups + [tail])


def _plan_view(slug, saved):
    meta = PLAN_BY_SLUG[slug]
    gst, total = gst_total(saved["price"])
    return {
        **meta,
        "active": saved["active"],
        "price": saved["price"],
        "gst": gst,
        "total": total,
        "price_inr": inr(saved["price"]),
        "total_inr": inr(total),
        "tagline": saved["tagline"],
        "badge": saved["badge"],
        "money_back": saved["money_back"],
        "is_free": slug == FREE_SLUG,
        "features": dict(saved["features"]),
    }


def all_plans(config=None):
    config = config or get_config()
    return [_plan_view(p["slug"], config["plans"][p["slug"]]) for p in PLANS]


def live_plans(config=None, paid_only=False):
    """Plans buyers can pick now. Empty list → show the classic plans.

    paid_only drops the free plan: upgrades, renewals, insurance and WhatsApp sales.
    """
    config = config or get_config()
    if not config["enabled"]:
        return []
    return [
        p for p in all_plans(config) if p["active"] and not (paid_only and p["is_free"])
    ]


def checkout_plan(slug, config=None, allow_free=False):
    """The plan to charge for, or None when that plan is not on sale right now.

    The free plan is only for a new signup (allow_free); every other checkout is paid.
    """
    slug = str(slug or "").strip().lower()
    if slug not in PLAN_BY_SLUG or (slug == FREE_SLUG and not allow_free):
        return None
    for plan in live_plans(config):
        if plan["slug"] == slug:
            return plan
    return None


def _avatar_url(agent):
    """Static URL of an AI agent's photo, or '' when the file is not deployed.

    The manifest storage raises for a missing file; a plan page must never 500 for a photo.
    """
    if not agent:
        return ""
    from django.contrib.staticfiles.storage import staticfiles_storage

    try:
        return staticfiles_storage.url(f"images/ai_agents/{agent}.webp")
    except ValueError:
        return ""


def comparison_rows(plans, config=None):
    """Rows for the buyer/admin comparison table, grouped by category."""
    all_features = feature_list(config)
    rows = []
    for cat_key, cat_label, cat_hint, cat_icon, cat_tone in CATEGORIES:
        features = [f for f in all_features if f["cat"] == cat_key]
        for index, feature in enumerate(features):
            rows.append(
                {
                    "feature": feature,
                    "category": {
                        "key": cat_key,
                        "label": cat_label,
                        "hint": cat_hint,
                        "icon": cat_icon,
                        "tone": cat_tone,
                    },
                    "avatar": _avatar_url(feature.get("agent")),
                    "first_in_category": index == 0,
                    "category_size": len(features),
                    "cells": [
                        display_value(feature, plan["features"].get(feature["key"]))
                        for plan in plans
                    ],
                }
            )
    return rows


def display_value(feature, value):
    """{'on': bool, 'text': str} for one table cell."""
    kind = feature["kind"]
    if kind == "bool":
        return {"on": bool(value), "text": ""}
    if kind == "grade":
        return {"on": bool(value), "text": value or ""}
    if value:
        return {"on": True, "text": f"{inr(value)} {feature.get('unit', '')}".strip()}
    return {"on": False, "text": ""}


def agent_growth_plan(agent, config=None):
    """The growth plan an agent paid for and still holds, with live features; else None.

    A plan switched off later keeps working for people who already bought it
    (off only stops new sales). Expiry counts only while Admin → Settings →
    Security → "Enforce subscription expiry" is on, the same rule as classic plans.
    """
    if agent is None or not getattr(agent, "pk", None):
        return None
    from apps.agents.models import AgentSubscription
    from apps.agents.services.subscription_expiry import expiry_enforced, still_valid_q

    try:
        subs = AgentSubscription.objects.filter(
            agent_id=agent.pk,
            payment_status="completed",
            status="active",
            growth_plan__startswith=GROWTH_PREFIX,
        )
        if expiry_enforced():
            subs = subs.filter(still_valid_q())
        sub = (
            subs.order_by("-expires_at", "-id")
            .only("growth_plan", "expires_at")
            .first()
        )
    except Exception:
        logger.exception("Growth plan lookup failed for agent %s", agent.pk)
        return None
    if not sub or sub.growth_plan not in PLAN_BY_SLUG:
        return None
    config = config or get_config()
    plan = _plan_view(sub.growth_plan, config["plans"][sub.growth_plan])
    plan["expires_at"] = sub.expires_at
    return plan


def growth_feature(agent, key):
    """Value of one feature in the growth plan the agent holds now (False/0/'' when none)."""
    plan = agent_growth_plan(agent)
    feature = FEATURE_BY_KEY.get(key)
    if not plan or not feature:
        return clean_value(feature, None) if feature else None
    return plan["features"].get(key, clean_value(feature, None))


def unlocked_attrs(plan):
    """show_* attributes the plan turns on in the existing dashboard gating."""
    if not plan:
        return set()
    from apps.agents.services.feature_unlock import FEATURE_ATTR_MAP

    attrs = set()
    for key, value in plan["features"].items():
        if not value:
            continue
        for feature_slug in FEATURE_BY_KEY.get(key, {}).get("unlocks", ()):
            attrs.update(FEATURE_ATTR_MAP.get(feature_slug, ()))
    return attrs


def plan_cards(plan, config=None):
    """Included features of one plan for the dashboard card, in table order.

    status: 'active' = switches on a dashboard tool now; 'team' = active, and our
    sales team sets it up for the agent (AI agents, tools, marketing services).
    """
    if not plan:
        return []
    items = []
    for feature in feature_list(config):
        cell = display_value(feature, plan["features"].get(feature["key"]))
        if not cell["on"]:
            continue
        status = "active" if feature.get("unlocks") else "team"
        items.append({"feature": feature, "text": cell["text"], "status": status})
    return items


def growth_slug_from_label(label):
    """gp_* slug for an order label stored in selected_plan / invoice.plan_name, else ''."""
    text = str(label or "").strip().lower()
    if text.endswith(" (renewal)"):
        text = text[: -len(" (renewal)")]
    return SLUG_BY_ORDER_LABEL.get(text, "")


def add_highlights(plans, config=None):
    """Card bullets: what each plan adds over the plan shown before it."""
    features = feature_list(config)
    previous = None
    for plan in plans:
        items = []
        for feature in features:
            cell = display_value(feature, plan['features'].get(feature['key']))
            if not cell['on']:
                continue
            if previous and display_value(feature, previous['features'].get(feature['key'])) == cell:
                continue
            items.append({'label': feature['label'], 'text': cell['text'], 'icon': feature['icon']})
        plan['highlights'] = items
        plan['inherits'] = previous['name'] if previous else ''
        previous = plan
    return plans


def renewal_growth_plan(agent, config=None):
    """Growth plan to renew: the agent's current paid plan, if it is a growth plan.

    The current plan is the latest *active* paid row; superseded rows are inactive
    and may expire later (an early classic renewal before a growth purchase), so they
    are only a fallback when nothing is active (e.g. rows marked expired).
    Works for switched-off plans too, priced from the current admin config.
    """
    from apps.agents.models import AgentSubscription

    paid = AgentSubscription.objects.filter(agent_id=agent.pk, payment_status="completed")
    latest = (
        paid.filter(status="active").order_by("-expires_at", "-id").only("growth_plan").first()
        or paid.order_by("-expires_at", "-id").only("growth_plan").first()
    )
    slug = getattr(latest, "growth_plan", None) or ""
    if slug not in PLAN_BY_SLUG or slug == FREE_SLUG:  # free never expires, nothing to renew
        return None
    config = config or get_config()
    return _plan_view(slug, config["plans"][slug])


def upgrade_allowed(agent, plan, is_trial_or_unpaid=False, held=None):
    """May this paid agent buy `plan` from the dashboard? Only a step up.

    Growth holders move to a pricier growth plan; classic agents may take a
    growth plan whose base tier is not below their current tier. Pass `held`
    (an agent_growth_plan result, or False for "none held") to skip the lookup.
    """
    from plan_upgrade_handoff import growth_upgrade_allowed

    if not is_trial_or_unpaid and held is None:
        held = agent_growth_plan(agent)
    return growth_upgrade_allowed(
        plan["price"], plan["base"], (held or {}).get("price"), agent.plan_type, is_trial_or_unpaid
    )


def is_trial_or_unpaid(agent):
    """Trial, event or never-paid agents may pick any growth plan (no step-up rule)."""
    from apps.agents.services.account_auth import agent_has_completed_payment

    return bool(
        agent.isOnFreeTrial()
        or agent.status in ("event_challenge", "trial")
        or getattr(agent, "event_referral_participant", None) is not None
        or not agent_has_completed_payment(agent)
    )


def upgrade_options(agent, is_trial_or_unpaid=False, held=None, config=None):
    """Live growth plans this agent can buy from the dashboard, cheapest first."""
    config = config or get_config()
    if held is None and not is_trial_or_unpaid:
        held = agent_growth_plan(agent, config) or False  # False = looked up, none held
    return [
        p
        for p in live_plans(config, paid_only=True)
        if upgrade_allowed(agent, p, is_trial_or_unpaid, held=held)
    ]


def free_plan_subscriptions():
    """Active free-plan rows. An agent with one is a free (Digital ID) agent: profile page and
    dashboard, but not listed in Find Agents. Buying a paid plan supersedes the row."""
    from apps.agents.models import AgentSubscription

    return AgentSubscription.objects.filter(
        growth_plan=FREE_SLUG, payment_status="completed", status="active"
    )


# Raw-SQL twin of free_plan_subscriptions() for queries that alias agents as `a`.
FREE_AGENT_SQL = """EXISTS (
    SELECT 1 FROM agent_subscriptions fs
    WHERE fs.agent_id = a.id AND fs.growth_plan = 'gp_free'
      AND fs.status = 'active' AND fs.payment_status = 'completed'
)"""


def holds_free_plan(agent):
    if agent is None or not getattr(agent, "pk", None):
        return False
    return free_plan_subscriptions().filter(agent_id=agent.pk).exists()
