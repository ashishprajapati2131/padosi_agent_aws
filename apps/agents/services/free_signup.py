"""Free "Digital ID Only" signup for the mobile app (POST /api/v1/agents/register).

The website does this in steps: the step 1 form, the plan page, then a ₹0 checkout.
The app sends everything in one request, so this runs the same checks and the same
activation (`_activate_paid_subscription`) in one go. Fields arrive already
validated by `fastapi_app.schemas.free_signup.FreeSignupRequest`.
"""

import logging

from django.core.cache import cache
from django.db import transaction

logger = logging.getLogger(__name__)

APP_DRAFT_SESSION = "app-free-signup"
# A double tap on "Sign up" sends two requests; the second waits for the first.
SIGNUP_LOCK_SECONDS = 60

CLOSED_MSG = "Free sign-up is closed right now. Please try again later."
PORTAL_EMAIL_MSG = (
    "This email is already used by a PadosiAgent partner or staff account. "
    "Please sign up with a different email."
)
PINCODE_MSG = "This pincode was not found. Please enter a valid pincode."
MOBILE_TAKEN_MSG = (
    "This mobile number is already registered with another account. "
    "Please log in with that account, or use a different mobile number."
)
IN_PROGRESS_MSG = "Your sign-up is already being processed. Please wait a moment."
REGISTERED_MSG = "You are already registered with this email. Please log in."
BLOCKED_MSG = "This email cannot be used to sign up. Please contact support."
WRONG_PASSWORD_MSG = (
    "This email is already registered. Please log in, or reset your password."
)
TOO_MANY_TRIES_MSG = (
    "Too many failed attempts for this account. "
    "Please wait 15 minutes or reset your password."
)
OTHER_MOBILE_MSG = (
    "A sign-up with this email is already in progress. "
    "Please use the same mobile number you started with."
)


class FreeSignupError(Exception):
    """A refusal shown to the user as it is. `status` is the HTTP code."""

    def __init__(self, message, status=422, field=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.field = field


def register_free_agent(*, fullname, email, mobile, pincode, segments, password):
    """Put this person on the free plan with their own password.

    Returns the agent (pending_approval, free plan active) or raises FreeSignupError.
    """
    from apps.agents.services.account_auth import email_owned_by_non_agent_account
    from apps.agents.services.growth_plans import FREE_SLUG, checkout_plan
    from apps.agents.views.registration import _resolve_registration_pincode

    plan = checkout_plan(FREE_SLUG, allow_free=True)
    if plan is None:
        raise FreeSignupError(CLOSED_MSG, status=403)
    # Agents are found by email: a staff / partner email would hand over that account.
    if email_owned_by_non_agent_account(email):
        logger.warning("App free signup refused for a portal-account email")
        raise FreeSignupError(PORTAL_EMAIL_MSG, field="email")
    pin_row = _resolve_registration_pincode(pincode)
    if not pin_row:
        raise FreeSignupError(PINCODE_MSG, field="pincode")

    lock_key = f"app_free_signup_{email}"
    if not cache.add(lock_key, 1, SIGNUP_LOCK_SECONDS):
        raise FreeSignupError(IN_PROGRESS_MSG, status=409)
    try:
        agent = _create_free_agent(
            plan,
            fullname=fullname,
            email=email,
            mobile=mobile,
            pincode=pincode,
            state=(pin_row.state or "").strip(),
            segments=segments,
            password=password,
        )
    finally:
        cache.delete(lock_key)

    try:
        from apps.agents.services.registration_leads import mark_payment_completed

        mark_payment_completed(agent)
    except Exception:
        logger.exception(
            "Lead sync failed after app free signup for agent %s", agent.id
        )
    return agent


def _create_free_agent(
    plan, *, fullname, email, mobile, pincode, state, segments, password
):
    from apps.agents.models import Agent, AgentDraft, AgentSubscription
    from apps.agents.services.account_auth import create_or_link_django_user
    from apps.agents.views.registration import (
        _activate_paid_subscription,
        create_agent_from_draft,
    )

    with transaction.atomic():
        # One mobile, one account (same rule as the website step 1).
        if (
            Agent.objects.filter(mobile=mobile)
            .exclude(email__iexact=email)
            .exclude(status="deleted")
            .exists()
        ):
            raise FreeSignupError(MOBILE_TAKEN_MSG, field="mobile")

        existing = Agent.objects.select_for_update().filter(email__iexact=email).first()
        if existing:
            _check_may_continue(existing, mobile, password)
            email = (
                existing.email
            )  # keep the stored spelling, or get_or_create makes a twin

        # Reuse a website draft so its step 2 details (photo, about...) are kept.
        draft = AgentDraft.objects.filter(email__iexact=email).first() or AgentDraft(
            session_key=APP_DRAFT_SESSION
        )
        draft.email = email
        draft.email_verified = True
        draft.fullname = fullname
        draft.mobile = mobile
        draft.agent_pincode = pincode
        draft.state = state
        draft.segments = segments
        draft.registration_step = 1
        draft.save()

        agent = create_agent_from_draft(draft, plan["base"], plan["order_label"])
        # Their own password, on both `users` and `auth_user`.
        create_or_link_django_user(agent, plain_password=password)
        agent.registration_step = 2
        agent.save(update_fields=["registration_step", "updated_at"])

        subscription = AgentSubscription.objects.create(
            agent=agent,
            selected_plan=plan["order_label"],
            growth_plan=plan["slug"],
            registration_amount=0,
            payment_status="pending",
            status="inactive",
        )
        # Same activation as the website's ₹0 checkout: no end date, awaiting approval,
        # welcome email after commit.
        _activate_paid_subscription(
            agent, subscription, payment={"id": None}, log_label="[app_free_signup]"
        )
    logger.info("App free signup: agent %s on %s", agent.id, plan["slug"])
    return agent


def _check_may_continue(agent, mobile, password):
    """Only a sign-up still in progress may be finished here, and only by its owner."""
    from apps.agents.services.account_auth import (
        BLOCKED_DASHBOARD_STATUSES,
        _usable_hash,
        verify_agent_password,
    )
    from apps.agents.services.registration_leads import normalize_phone
    from apps.agents.views.auth import (
        check_email_login_throttle,
        record_email_login_failure,
    )
    from apps.agents.views.registration_common import STEP1_REUSABLE_STATUSES

    if agent.status not in STEP1_REUSABLE_STATUSES:
        if agent.status in BLOCKED_DASHBOARD_STATUSES:
            raise FreeSignupError(BLOCKED_MSG, status=403, field="email")
        raise FreeSignupError(REGISTERED_MSG, status=409, field="email")

    # Guessing a password here counts against the same per-account limit as login.
    if not check_email_login_throttle(agent.email):
        raise FreeSignupError(TOO_MANY_TRIES_MSG, status=429)
    matches, laravel_user, django_user = verify_agent_password(
        agent.email, password, agent
    )
    if matches:
        return
    if any(
        _usable_hash(getattr(u, "password", None)) for u in (laravel_user, django_user)
    ):
        record_email_login_failure(agent.email)
        raise FreeSignupError(WRONG_PASSWORD_MSG, status=409, field="password")
    # No password yet: like the website, only the mobile it was started with continues it.
    if normalize_phone(mobile) != normalize_phone(agent.mobile):
        raise FreeSignupError(OTHER_MOBILE_MSG, status=409, field="mobile")
