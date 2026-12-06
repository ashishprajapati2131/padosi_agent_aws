"""One-time app-to-website plan upgrade links.

Shared by FastAPI (issues the link) and Django (consumes it). No framework imports.
The raw token is never stored; callers persist only the SHA-256 hash.
"""
import hashlib
import secrets
from datetime import datetime, timedelta
from urllib.parse import quote

HANDOFF_TTL_SECONDS = 180
ALLOWED_UPGRADE_SLUGS = ('starter', 'professional')
# Not a plan: this handoff opens the dashboard's AI Agents tab, where AI agents are hired and paid for.
AI_AGENTS_HANDOFF = 'ai-agents'
PLAN_RANK = {
    '': 0,
    'free_trial': 0,
    'starter': 1,
    'professional': 2,
    'exclusive': 3,
}

_SLUG_ALIASES = {
    'basic': 'starter',
    'standard': 'starter',
    'pro': 'professional',
}


def normalize_upgrade_slug(raw):
    slug = str(raw or '').strip().lower().replace(' ', '_').replace('-', '_')
    return _SLUG_ALIASES.get(slug, slug)


def plan_rank(slug):
    return PLAN_RANK.get(normalize_upgrade_slug(slug), 0)


def growth_upgrade_allowed(plan_price, plan_base, held_price, current_plan, trial_or_unpaid=False):
    """May an agent buy this Digital Growth Plan? Only a step up (website and app use this one rule).

    held_price: price of the growth plan the agent already holds (0/None when none).
    """
    if trial_or_unpaid:
        return True
    if held_price:
        return plan_price > held_price
    return plan_rank(plan_base) >= plan_rank(current_plan)


def upgrade_target_allowed(current_plan, target_slug):
    """True when target is a paid plan strictly above the agent's current plan."""
    target = normalize_upgrade_slug(target_slug)
    if target not in ALLOWED_UPGRADE_SLUGS:
        return False
    return plan_rank(current_plan) < plan_rank(target)


def allowed_handoff_targets(current_plan):
    """Paid plan slugs the agent may upgrade to from their current plan."""
    current = normalize_upgrade_slug(current_plan)
    return [
        slug for slug in ALLOWED_UPGRADE_SLUGS
        if upgrade_target_allowed(current, slug)
    ]


def suggest_upgrade_slug(current_plan):
    """
    Default target when the app taps Upgrade without picking a plan.

    Picks the highest allowed tier (usually professional for starter/trial).
    """
    targets = allowed_handoff_targets(current_plan)
    if not targets:
        return None
    return max(targets, key=plan_rank)


def new_handoff_token():
    return secrets.token_urlsafe(32)


def hash_handoff_token(token):
    return hashlib.sha256(str(token or '').encode('utf-8')).hexdigest()


def handoff_expiry(now=None):
    now = now or datetime.now()
    return now + timedelta(seconds=HANDOFF_TTL_SECONDS)


def build_handoff_url(base_url, token):
    base = (base_url or '').rstrip('/')
    return f"{base}/agent/app-upgrade/?token={quote(str(token or ''), safe='')}"
