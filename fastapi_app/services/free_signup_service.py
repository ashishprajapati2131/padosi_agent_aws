"""App signup on the free "Digital ID Only" plan: per-IP limit, account, login token.

The account is made by apps.agents.services.free_signup (Django), the same path as
the website's ₹0 checkout. This layer limits attempts and hands back a login token
shaped like POST /v1/agents/login, so the app treats both the same way.
"""

import logging
from datetime import datetime

from fastapi import Request
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from fastapi_app.middleware.rate_limiter import incr_window_counter, shared_cache
from fastapi_app.repositories.user_repository import UserRepository
from fastapi_app.schemas.free_signup import FreeSignupRequest
from fastapi_app.utils.auth import generate_and_register_token

logger = logging.getLogger(__name__)

# Every attempt counts: each signup sends a welcome email and creates an account.
SIGNUP_IP_MAX_ATTEMPTS = 10
SIGNUP_IP_WINDOW_SECONDS = 3600

WELCOME_MSG = "Welcome to PadosiAgent! Your free Digital ID is ready."
LOGIN_LATER_MSG = "Your account is ready. Please log in with your email and password."
FAILED_MSG = "We could not create your account right now. Please try again."
TOO_MANY_MSG = "Too many sign-up attempts. Please try again after an hour."


def _fail(status_code: int, message: str, field: str | None = None) -> JSONResponse:
    content = {"success": False, "message": message}
    if field:
        content["errors"] = {
            field: [message]
        }  # same shape as the 422 validation errors
    return JSONResponse(status_code=status_code, content=content)


def _attempt_allowed(ip: str) -> bool:
    cache = shared_cache()
    if cache is None:
        return True
    try:
        hits = incr_window_counter(
            cache, f"api_signup_ip_{ip}", SIGNUP_IP_WINDOW_SECONDS
        )
    except Exception:
        logger.exception("Signup rate-limit counter failed")
        return True
    return hits <= SIGNUP_IP_MAX_ATTEMPTS


class FreeSignupService:
    def __init__(self, db: Session):
        self.db = db

    def register(self, request: FreeSignupRequest, req: Request) -> JSONResponse:
        from fastapi_app.utils.client_ip import get_client_ip

        if not _attempt_allowed(get_client_ip(req)):
            return _fail(429, TOO_MANY_MSG)

        from django.db import close_old_connections

        from apps.agents.services.free_signup import (
            FreeSignupError,
            register_free_agent,
        )

        # Outside Django's request cycle, which is what normally drops dead DB connections.
        close_old_connections()
        try:
            agent = register_free_agent(**request.model_dump())
        except FreeSignupError as err:
            return _fail(err.status, err.message, err.field)
        except Exception:
            logger.exception("App free signup failed")
            return _fail(500, FAILED_MSG)
        finally:
            close_old_connections()

        token = self._issue_token(request.email)
        return JSONResponse(
            status_code=201,
            content={
                "success": True,
                "message": WELCOME_MSG if token else LOGIN_LATER_MSG,
                "access_token": token,
                "token_type": "bearer" if token else None,
                "expires_in": None,  # like login: valid until logout
                "agent_status": agent.status,
            },
        )

    def _issue_token(self, email: str) -> str | None:
        """Login token for the new account; None sends the app to the login screen."""
        user = UserRepository(self.db).get_by_email(email)
        if user is None or user.role != "agent":
            logger.error("App free signup: no agent users row for the new account")
            return None
        try:
            user.last_login_at = datetime.now()  # naive IST, same clock as Django
            token = generate_and_register_token(
                db=self.db, email=user.email, role=user.role, user_id=user.id
            )
            self.db.commit()
            return token
        except Exception:
            self.db.rollback()
            logger.exception("App free signup: token issue failed")
            return None
