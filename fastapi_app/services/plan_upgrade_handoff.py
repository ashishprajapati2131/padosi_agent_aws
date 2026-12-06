"""Issue a short-lived website URL that opens this agent's plan upgrade."""
import logging
from datetime import datetime, timedelta

from fastapi import HTTPException, status

from fastapi_app.config import settings
from fastapi_app.models.plan_upgrade_handoff import PlanUpgradeHandoff
from fastapi_app.services import growth_plans
from plan_upgrade_handoff import (
    AI_AGENTS_HANDOFF,
    ALLOWED_UPGRADE_SLUGS,
    HANDOFF_TTL_SECONDS,
    allowed_handoff_targets,
    build_handoff_url,
    handoff_expiry,
    hash_handoff_token,
    new_handoff_token,
    normalize_upgrade_slug,
    suggest_upgrade_slug,
    upgrade_target_allowed,
)

logger = logging.getLogger(__name__)

MAX_HANDOFFS_PER_MINUTE = 5


def growth_upgrade_targets(db, agent) -> list:
    """Live growth plans this agent may buy now; [] when off or on lookup failure."""
    try:
        config = growth_plans.load_growth_config(db)
        if not growth_plans.live_slugs(config, paid_only=True):
            return []
        held = growth_plans.current_growth_slug(db, agent)
        return growth_plans.allowed_growth_slugs(config, getattr(agent, "plan_type", ""), held)
    except Exception:
        logger.exception("Growth plan upgrade targets could not be loaded")
        db.rollback()
        return []


def upgrade_overview(db, agent) -> dict:
    """What the app may offer: classic slugs, growth slugs and the one to suggest.

    An agent on a growth plan only moves up within growth plans (the website refuses a
    classic plan for them). While growth plans are on sale, a growth plan is suggested.
    """
    plan_type = getattr(agent, "plan_type", "") or ""
    growth = growth_upgrade_targets(db, agent)
    classic = allowed_handoff_targets(plan_type)
    classic_suggested = suggest_upgrade_slug(plan_type)
    holds_growth = _holds_growth_plan(db, agent)
    if holds_growth:
        classic, classic_suggested = [], None
    suggested = growth[0] if growth else classic_suggested
    return {
        "allowed_plan_slugs": classic,
        "allowed_growth_slugs": growth,
        "suggested_plan_slug": suggested,
        "can_upgrade": bool(suggested),
        "holds_growth": holds_growth,
    }


def _holds_growth_plan(db, agent) -> bool:
    """A paid growth plan; the free plan may still move up to a classic plan."""
    try:
        return growth_plans.current_growth_slug(db, agent) not in (None, growth_plans.FREE_SLUG)
    except Exception:
        logger.exception("Growth plan lookup failed")
        db.rollback()
        return False


def issue_plan_upgrade_handoff(db, agent, plan_slug=None) -> dict:
    raw = (plan_slug or '').strip()
    overview = upgrade_overview(db, agent)
    target = normalize_upgrade_slug(raw) if raw else overview["suggested_plan_slug"]
    if not target:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No upgrade is available for your current plan.",
        )
    if target in growth_plans.PLAN_BY_SLUG:
        if target not in overview["allowed_growth_slugs"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This plan is not available for your account right now.",
            )
    elif overview["holds_growth"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You are on a Digital Growth Plan. Choose a higher growth plan to upgrade.",
        )
    elif target not in ALLOWED_UPGRADE_SLUGS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Choose Starter or Professional to upgrade.",
        )
    elif not upgrade_target_allowed(getattr(agent, "plan_type", ""), target):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="You are already on this plan or a higher plan.",
        )
    return _issue_handoff(db, agent, target)


def issue_ai_agents_handoff(db, agent) -> dict:
    """A one-time link that opens the website's AI Agents tab for this agent, where AI agents are paid for."""
    return _issue_handoff(db, agent, AI_AGENTS_HANDOFF)


def _issue_handoff(db, agent, target) -> dict:
    now = datetime.now()
    recent = (
        db.query(PlanUpgradeHandoff)
        .filter(
            PlanUpgradeHandoff.agent_id == agent.id,
            PlanUpgradeHandoff.created_at >= now - timedelta(seconds=60),
        )
        .count()
    )
    if recent >= MAX_HANDOFFS_PER_MINUTE:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many upgrade attempts. Please wait a minute and try again.",
        )

    raw = new_handoff_token()
    db.add(PlanUpgradeHandoff(
        token_hash=hash_handoff_token(raw),
        agent_id=agent.id,
        plan_slug=target,
        expires_at=handoff_expiry(now),
        created_at=now,
    ))
    db.commit()
    return {
        "success": True,
        "url": build_handoff_url(settings.APP_URL, raw),
        "expires_in": HANDOFF_TTL_SECONDS,
        "plan_slug": target,
    }
