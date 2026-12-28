from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class RegisterIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=1000, repr=False)
    name: str = Field("", max_length=120)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=1000, repr=False)


class EmailIn(BaseModel):
    email: EmailStr


class TokenIn(BaseModel):
    token: str = Field(max_length=200, repr=False)


class ResetIn(TokenIn):
    password: str = Field(max_length=1000, repr=False)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(max_length=1000, repr=False)
    new_password: str = Field(max_length=1000, repr=False)


class ProfileIn(BaseModel):
    name: str = Field(max_length=120)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    email: str
    name: str
    email_verified_at: datetime | None


class MfaChallenge(BaseModel):
    """The password was right. Send the challenge with a second factor to /auth/mfa/verify within five minutes."""

    mfa_required: Literal[True] = True
    challenge: str
    methods: list[str] = Field(description="totp | passkey | recovery_code")


class OrganizationBrief(BaseModel):
    id: str
    name: str
    slug: str
    role: str
    permissions: list[str]
    access: str = Field("ok", description="ok | mfa_required | sso_required: what this session still lacks to enter")


class SessionBrief(BaseModel):
    method: str = Field(description="password | sso")
    limited_to_organization_id: str | None = Field(description="Set for single sign-on: valid only there")
    mfa: bool
    step_up_until: datetime | None = Field(description="Sensitive actions work until then without confirming again")


class MeOut(BaseModel):
    user: UserOut
    session: SessionBrief
    organizations: list[OrganizationBrief]


class SessionOut(BaseModel):
    id: str
    ip: str
    user_agent: str
    created_at: datetime
    expires_at: datetime
    method: str
    current: bool


class Accepted(BaseModel):
    message: str
