"""Request for POST /api/v1/agents/register (free "Digital ID Only" signup).

Format rules match the website's step 1 (apps/agents/views/registration.py);
checks that need the database run in apps.agents.services.free_signup.
"""

import re
from typing import List

from pydantic import BaseModel, ConfigDict, EmailStr, field_validator

from fastapi_app.schemas.auth import validate_password_strength

# apps/agents/views/registration_common.INSURANCE_SEGMENTS
SEGMENTS = ("health", "life", "motor", "sme")

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._\-]{1,69}")
_MOBILE_RE = re.compile(r"[6-9]\d{9}")
_PINCODE_RE = re.compile(r"[1-9]\d{5}")


class FreeSignupRequest(BaseModel):
    # The app can only make free accounts: a request naming a plan (or any other field)
    # is refused with 422 and no account is created.
    model_config = ConfigDict(extra="forbid")

    fullname: str
    email: EmailStr
    mobile: str
    pincode: str
    segments: List[str]
    password: str

    @field_validator("fullname")
    @classmethod
    def check_fullname(cls, v: str) -> str:
        v = " ".join(v.split())
        if not _NAME_RE.fullmatch(v) or not re.search(r"[A-Za-z].*[A-Za-z]", v):
            raise ValueError("Please enter a valid full name (2–70 characters).")
        return v

    @field_validator("email")
    @classmethod
    def lower_email(cls, v: str) -> str:
        return v.strip().lower()

    @field_validator("mobile")
    @classmethod
    def check_mobile(cls, v: str) -> str:
        digits = re.sub(r"\D", "", v)
        if len(digits) == 12 and digits.startswith("91"):
            digits = digits[2:]
        elif len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if not _MOBILE_RE.fullmatch(digits):
            raise ValueError(
                "Please enter a valid 10-digit mobile number starting with 6-9."
            )
        return digits

    @field_validator("pincode")
    @classmethod
    def check_pincode(cls, v: str) -> str:
        v = v.strip()
        if not _PINCODE_RE.fullmatch(v):
            raise ValueError("Please enter a valid 6-digit pincode.")
        return v

    @field_validator("segments")
    @classmethod
    def check_segments(cls, v: List[str]) -> List[str]:
        picked = list(dict.fromkeys(s.strip().lower() for s in v))
        if not picked or any(s not in SEGMENTS for s in picked):
            raise ValueError(
                "Please select at least one insurance segment: health, life, motor or sme."
            )
        return picked

    @field_validator("password")
    @classmethod
    def check_password(cls, v: str) -> str:
        return validate_password_strength(v)
