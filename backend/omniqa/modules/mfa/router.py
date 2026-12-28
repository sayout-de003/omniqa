from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from ...core.client_ip import client_ip
from ...core.context import SESSION_COOKIE, STEP_UP, Ctx, Principal, need_step_up, require
from ...core.errors import Forbidden, Invalid, NotFound, Unauthenticated, Unavailable
from ...core.tenancy import system_session
from ...db.models import User, UserSession, now
from ..auth import service as auth
from ..auth.router import AccountUser, set_session_cookie
from ..auth.schemas import UserOut
from ..members.service import controls_account, end_sessions, get_membership, require_covers
from ..notifications.email import send_email
from . import service

router = APIRouter()
Json = dict[str, Any]


class PasskeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    created_at: datetime
    last_used_at: datetime | None


class MfaOut(BaseModel):
    enabled: bool
    totp: bool
    passkeys: list[PasskeyOut]
    passkeys_available: bool = Field(description="False when the dashboard has no https:// host name")
    recovery_codes_left: int


class TotpOut(BaseModel):
    secret: str = Field(description="To type in by hand")
    otpauth_uri: str = Field(description="Show it as a QR code. Draw it in the browser: this is a secret")


class CodeIn(BaseModel):
    code: str = Field(min_length=6, max_length=40, repr=False)


class RecoveryCodesOut(BaseModel):
    recovery_codes: list[str] | None = Field(description="Shown only this once. null when there already were some")


class PasskeyIn(BaseModel):
    name: str = Field("", max_length=80)
    credential: Json = Field(description="PublicKeyCredential.toJSON() from navigator.credentials.create()")


class PasskeyCreated(PasskeyOut, RecoveryCodesOut):
    pass


class ChallengeIn(BaseModel):
    challenge: str = Field(max_length=200, repr=False)


class ProofIn(BaseModel):
    code: str | None = Field(None, min_length=6, max_length=40, repr=False, description="TOTP or recovery code")
    passkey: Json | None = Field(None, description="PublicKeyCredential.toJSON() from navigator.credentials.get()")


class VerifyIn(ChallengeIn, ProofIn):
    @model_validator(mode="after")
    def _one(self):
        if (self.code is None) == (self.passkey is None):
            raise ValueError("Send either code or passkey")
        return self


class StepUpIn(ProofIn):
    password: str | None = Field(None, max_length=1000, repr=False, description="Only for accounts without MFA")

    @model_validator(mode="after")
    def _one(self):
        if sum(x is not None for x in (self.code, self.passkey, self.password)) != 1:
            raise ValueError("Send one of code, passkey or password")
        return self


class StepUpOut(BaseModel):
    step_up_until: datetime


def _fresh_user(user: AccountUser) -> Principal:
    need_step_up(user)
    return user


FreshUser = Annotated[Principal, Depends(_fresh_user)]


@router.get("/auth/mfa", response_model=MfaOut)
def mfa_status(user: AccountUser):
    with system_session() as db:
        on = service.methods(db, user.id)
        try:
            available = bool(service.relying_party())
        except Unavailable:
            available = False
        return MfaOut(enabled=bool(on), totp="totp" in on, passkeys_available=available,
                      passkeys=[PasskeyOut.model_validate(p) for p in service.passkeys(db, user.id)],
                      recovery_codes_left=service.recovery_codes_left(db, user.id))


def _changed(db, user: Principal, request: Request, action: str) -> None:
    """After a new factor: this session has shown it, the others have not."""
    db.get(UserSession, user.session_id).mfa_at = now()
    auth.revoke_sessions(db, user.id, except_token=request.cookies.get(SESSION_COOKIE))
    auth.audit_user(db, user.id, action, ip=user.ip)


def _mail(email: str, what: str) -> None:
    send_email(email, f"OmniQA: {what}", f"{what}.\n\nIf this was not you, change your password and tell the people who "
               "manage your organization.")


@router.post("/auth/mfa/totp", response_model=TotpOut)
def start_totp(user: FreshUser):
    with system_session() as db:
        secret, uri = service.begin_totp(db, db.get(User, user.id))
        return TotpOut(secret=secret, otpauth_uri=uri)


@router.post("/auth/mfa/totp/confirm", response_model=RecoveryCodesOut)
def confirm_totp(body: CodeIn, request: Request, tasks: BackgroundTasks, user: FreshUser):
    with system_session() as db:
        codes = service.confirm_totp(db, user.id, body.code)
        _changed(db, user, request, "auth.mfa_enabled")
    tasks.add_task(_mail, user.email, "An authenticator app was added to your account")
    return RecoveryCodesOut(recovery_codes=codes)


@router.delete("/auth/mfa/totp", status_code=204)
def remove_totp(tasks: BackgroundTasks, user: FreshUser):
    with system_session() as db:
        service.remove_totp(db, user.id)
        auth.audit_user(db, user.id, "auth.mfa_removed", ip=user.ip, factor="totp")
    tasks.add_task(_mail, user.email, "The authenticator app was removed from your account")


@router.post("/auth/mfa/recovery-codes", response_model=RecoveryCodesOut)
def renew_recovery_codes(user: FreshUser):
    with system_session() as db:
        if not service.methods(db, user.id):
            raise Invalid("Set up an authenticator app or a passkey first.")
        auth.audit_user(db, user.id, "auth.recovery_codes_renewed", ip=user.ip)
        return RecoveryCodesOut(recovery_codes=service.new_recovery_codes(db, user.id))


@router.post("/auth/mfa/passkeys/options", response_model=Json)
def passkey_registration_options(user: FreshUser):
    """For PublicKeyCredential.parseCreationOptionsFromJSON()."""
    with system_session() as db:
        return service.registration_options(db, db.get(User, user.id))


@router.post("/auth/mfa/passkeys", response_model=PasskeyCreated, status_code=201)
def add_passkey(body: PasskeyIn, request: Request, tasks: BackgroundTasks, user: FreshUser):
    with system_session() as db:
        row, codes = service.add_passkey(db, user.id, body.name, body.credential)
        _changed(db, user, request, "auth.mfa_enabled")
        out = PasskeyCreated(**PasskeyOut.model_validate(row).model_dump(), recovery_codes=codes)
    tasks.add_task(_mail, user.email, "A passkey was added to your account")
    return out


@router.delete("/auth/mfa/passkeys/{passkey_id}", status_code=204)
def remove_passkey(passkey_id: str, tasks: BackgroundTasks, user: FreshUser):
    with system_session() as db:
        if not service.remove_passkey(db, user.id, passkey_id):
            raise NotFound("Passkey not found")
        auth.audit_user(db, user.id, "auth.mfa_removed", ip=user.ip, factor="passkey")
    tasks.add_task(_mail, user.email, "A passkey was removed from your account")


# ---------------------------------------------------------------- signing in and stepping up
def _limit(request: Request) -> None:
    auth.rate_limit("mfa-ip", client_ip(request), limit=100, window_seconds=900)


@router.post("/auth/mfa/verify/passkey-options", response_model=Json)
def passkey_login_options(body: ChallengeIn, request: Request):
    """For PublicKeyCredential.parseRequestOptionsFromJSON()."""
    _limit(request)
    with system_session() as db:
        user = auth.peek_token(db, body.challenge, "mfa_login")
        return service.authentication_options(db, user.id, "passkey_login")


@router.post("/auth/mfa/verify", response_model=UserOut)
def verify_login(body: VerifyIn, request: Request, response: Response):
    """The second half of a login. Only now does a session start."""
    _limit(request)
    with system_session() as db:
        user = auth.peek_token(db, body.challenge, "mfa_login")
        if body.passkey is not None:
            service.check_passkey(db, user.id, body.passkey, "passkey_login")
        else:
            service.check_code(db, user.id, body.code)
        auth.use_token(db, body.challenge, "mfa_login")
        token = auth.finish_login(db, user, ip=client_ip(request), user_agent=request.headers.get("user-agent", ""), mfa=True)
        out = UserOut.model_validate(user)
    set_session_cookie(response, token)
    return out


@router.post("/auth/step-up/passkey-options", response_model=Json)
def passkey_step_up_options(user: AccountUser):
    with system_session() as db:
        return service.authentication_options(db, user.id, "passkey_step_up")


@router.post("/auth/step-up", response_model=StepUpOut)
def step_up(body: StepUpIn, user: AccountUser):
    """Confirm who you are before a sensitive action. An account with MFA has to use it; a password is not enough.
    After single sign-on, sign in again through /auth/sso/start with `reauthenticate`."""
    auth.rate_limit("step-up", user.id, limit=10, window_seconds=900)
    with system_session() as db:
        if body.passkey is not None:
            service.check_passkey(db, user.id, body.passkey, "passkey_step_up")
        elif body.code is not None:
            service.check_code(db, user.id, body.code)
        elif service.methods(db, user.id):
            raise Invalid("Use your second factor to confirm.", code="mfa_needed")
        elif not auth.verify_password(db.get(User, user.id), body.password):
            raise Invalid("The password is wrong.", code="invalid_credentials")
        session = db.scalar(select(UserSession).where(UserSession.id == user.session_id, UserSession.revoked_at.is_(None)))
        if session is None:
            raise Unauthenticated("Your session has ended. Sign in again.")
        session.step_up_at = now()
        if body.password is None:
            session.mfa_at = now()
        return StepUpOut(step_up_until=session.step_up_at + STEP_UP)


# ---------------------------------------------------------------- reset by a manager
@router.post("/organizations/{organization_id}/members/{member_id}/mfa/reset", status_code=204)
def reset_member_mfa(organization_id: str, member_id: str, tasks: BackgroundTasks,
                     ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    """For someone who lost their phone and recovery codes. It ends all their sessions."""
    ctx.need_person()
    membership, role = get_membership(ctx, member_id)
    if membership.user_id == ctx.principal.user_id:
        raise Forbidden("Someone else has to reset your MFA. You can use a recovery code yourself.")
    require_covers(ctx, role.permissions)
    with system_session() as db:
        user = db.get(User, membership.user_id)
        if not controls_account(db, ctx.org_id, user):
            # Otherwise anyone could invite a person and then weaken the account that also opens other organisations.
            raise Forbidden("This person also belongs to another organization. They have to use a recovery code.",
                            code="shared_account")
        service.reset(db, user.id)
        auth.revoke_sessions(db, user.id)
        auth.audit_user(db, user.id, "auth.mfa_reset", ip=ctx.ip, by=ctx.principal.user_id, organization_id=ctx.org_id)
        email = user.email
    ctx.audit("member.mfa_reset", "membership", member_id, user_id=membership.user_id)
    tasks.add_task(_mail, email, "A person who manages your organization reset your second factor")


@router.post("/organizations/{organization_id}/members/{member_id}/sessions/revoke", status_code=204)
def end_member_sessions(organization_id: str, member_id: str, ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    """Ends single sign-on sessions of this organization, and all of them when the account is the organization's own."""
    ctx.need_step_up()
    membership, role = get_membership(ctx, member_id)
    require_covers(ctx, role.permissions)
    with system_session() as db:
        end_sessions(db, ctx.org_id, db.get(User, membership.user_id))
    ctx.audit("member.sessions_ended", "membership", member_id, user_id=membership.user_id)
