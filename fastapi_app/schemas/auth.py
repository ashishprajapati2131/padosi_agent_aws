from pydantic import BaseModel, EmailStr, field_validator, model_validator
from typing import Optional, Dict, Any, Literal

class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class LoginResponse(BaseModel):
    success: bool
    message: str
    access_token: Optional[str] = None
    token_type: Optional[str] = None
    expires_in: Optional[int] = None
    agent_status: Optional[str] = None
    agent_data: Optional[Dict[str, Any]] = None

class AgentMeResponse(BaseModel):
    success: bool
    data: Optional[Dict[str, Any]] = None

class LogoutResponse(BaseModel):
    success: bool
    message: str

class ForgotPasswordRequest(BaseModel):
    email: EmailStr
    login_type: Literal["agent", "distributor"]

class ForgotPasswordResponse(BaseModel):
    success: bool
    message: str

def validate_password_strength(v: str) -> str:
    """Agent password rule, shared by reset-password and app signup."""
    if len(v) < 8:
        raise ValueError("Password must be at least 8 characters.")
    if not any(c.islower() for c in v):
        raise ValueError("Password must contain at least one lowercase letter.")
    if not any(c.isupper() for c in v):
        raise ValueError("Password must contain at least one uppercase letter.")
    if not any(c.isdigit() for c in v):
        raise ValueError("Password must contain at least one number.")
    if not any(not c.isalnum() for c in v):
        raise ValueError("The password must contain at least one special character.")
    return v

class ResetPasswordRequest(BaseModel):
    token: Optional[str] = None
    email: Optional[EmailStr] = None
    # Required when changing the password with a login token (no emailed reset token).
    current_password: Optional[str] = None
    password: str
    password_confirmation: str
    login_type: Optional[Literal["agent", "distributor"]] = "agent"

    @field_validator("password")
    @classmethod
    def check_password_strength(cls, v: str) -> str:
        return validate_password_strength(v)

    @model_validator(mode="after")
    def passwords_match(self) -> 'ResetPasswordRequest':
        if self.password != self.password_confirmation:
            raise ValueError("Passwords do not match.")
        return self

class ResetPasswordResponse(BaseModel):
    success: bool
    message: str

class PushTokenRequest(BaseModel):
    token: str
    platform: Optional[str] = "android"

class PushTokenResponse(BaseModel):
    success: bool
    message: str
