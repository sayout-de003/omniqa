from datetime import datetime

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


class OrganizationBrief(BaseModel):
    id: str
    name: str
    slug: str
    role: str
    permissions: list[str]


class MeOut(BaseModel):
    user: UserOut
    organizations: list[OrganizationBrief]


class SessionOut(BaseModel):
    id: str
    ip: str
    user_agent: str
    created_at: datetime
    expires_at: datetime
    current: bool


class Accepted(BaseModel):
    message: str
