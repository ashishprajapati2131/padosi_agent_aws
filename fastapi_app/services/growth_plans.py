"""Digital Growth Plans for the app: list, current plan, upgrade targets.

Config and feature tables come from apps/agents/services/growth_plans.py (pure
helpers only; its ORM/view helpers must not run here). The app never pays:
buying goes through the website handoff.
"""

import json
import logging
from datetime import datetime

from sqlalchemy import or_

from apps.agents.services.growth_plans import (
    FREE_SLUG,
    GROWTH_PREFIX,
    PLAN_BY_SLUG,
    PLANS,
    SETTING_KEY,
    display_value,
    feature_list,
    inr,
    sanitize_config,
)
from fastapi_app.models.agent_subscription import AgentSubscription
from fastapi_app.models.site_setting import SiteSetting
from fastapi_app.services.plan_pricing import gst_bundle
from plan_upgrade_handoff import growth_upgrade_allowed

logger = logging.getLogger(__name__)


def load_growth_config(db) -> dict:
    row = db.query(SiteSetting).filter(SiteSetting.key == SETTING_KEY).first()
    raw = getattr(row, "value", None) if row else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            logger.warning(
                "growth_plans_config is not valid JSON; growth plans stay off"
            )
            raw = None
    return sanitize_config(raw)


def expiry_enforced(db) -> bool:
    """Admin → Settings → Security → "Enforce subscription expiry", read on this session.

    Mirrors apps.agents.services.subscription_expiry.expiry_enforced without the Django ORM.
    """
    from apps.agents.services.subscription_expiry import SETTING_KEY as EXPIRY_KEY

    row = db.query(SiteSetting).filter(SiteSetting.key == EXPIRY_KEY).first()
    value = getattr(row, "value", None) if row else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return str(value if value is not None else "0").strip().lower() in ("1", "true", "yes", "on")


def live_slugs(config, paid_only=False) -> list:
    """Plans on sale now, in table order. Empty → the app shows only the classic plans.

    paid_only drops the free plan, which is only for a new website signup.
    """
    if not config["enabled"]:
        return []
    return [
        p["slug"]
        for p in PLANS
        if config["plans"][p["slug"]]["active"] and not (paid_only and p["slug"] == FREE_SLUG)
    ]


def current_growth_slug(db, agent):
    """gp_* slug of the agent's paid, unexpired growth plan (same rule as the website), else None."""
    if agent is None or not getattr(agent, "id", None):
        return None
    query = db.query(AgentSubscription.growth_plan).filter(
        AgentSubscription.agent_id == agent.id,
        AgentSubscription.payment_status == "completed",
        AgentSubscription.status == "active",
        AgentSubscription.growth_plan.startswith(GROWTH_PREFIX, autoescape=True),
    )
    # Same rule as the website: expiry counts only while the admin expiry switch is on.
    if expiry_enforced(db):
        query = query.filter(
            or_(
                AgentSubscription.expires_at.is_(None),
                AgentSubscription.expires_at > datetime.now(),
            )
        )
    sub = (
        query
        .order_by(AgentSubscription.expires_at.desc(), AgentSubscription.id.desc())
        .first()
    )
    slug = getattr(sub, "growth_plan", None)
    return slug if slug in PLAN_BY_SLUG else None


def allowed_growth_slugs(config, plan_type, held_slug) -> list:
    """Live plans priced above the held growth plan, never on a lower base tier."""
    held_price = config["plans"][held_slug]["price"] if held_slug in PLAN_BY_SLUG else 0
    return [
        slug
        for slug in live_slugs(config, paid_only=True)
        if growth_upgrade_allowed(config["plans"][slug]["price"], PLAN_BY_SLUG[slug]["base"], held_price, plan_type)
    ]


def growth_plan_items(config) -> list:
    all_features = feature_list(config)
    items = []
    for slug in live_slugs(config):
        saved = config["plans"][slug]
        base, gst, total = gst_bundle(saved["price"])
        features = []
        for feature in all_features:
            value = saved["features"].get(feature["key"])
            cell = display_value(feature, value)
            features.append(
                {
                    "key": feature["key"],
                    "label": feature["label"],
                    "hint": feature.get("hint", ""),
                    "category": feature["cat"],
                    "kind": feature["kind"],
                    "value": value,
                    "display_text": cell["text"],
                    "is_included": cell["on"],
                }
            )
        items.append(
            {
                "slug": slug,
                "name": PLAN_BY_SLUG[slug]["name"],
                "tagline": saved["tagline"],
                "badge": saved["badge"],
                "money_back": saved["money_back"],
                "base_price": base,
                "gst_amount": gst,
                "final_price_inclusive_gst": total,
                "formatted_price": f"₹{inr(base)}" if base else "Free",
                "formatted_final_price": f"₹{inr(total)}" if total else "Free",
                "features": features,
            }
        )
    return items
