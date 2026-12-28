from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select, true

from ...core.client_ip import client_ip
from ...core.config import get_settings
from ...core.context import SESSION_COOKIE, STEP_UP, Principal, authenticate
from ...core.crypto import hash_token
from ...core.errors import Forbidden, Invalid, NotFound
from ...core.pagination import PageOut
from ...core.policies import Policies, access_problem
from ...core.tenancy import system_session
from ...db.models import Membership, Organization, Role, User, UserSession, now
from ..notifications.email import send_email
from . import service
from .schemas import (
    Accepted,
    ChangePasswordIn,
    EmailIn,
    LoginIn,
    MeOut,
    MfaChallenge,
    OrganizationBrief,
    ProfileIn,
    RegisterIn,
    ResetIn,
    SessionBrief,
    SessionOut,
    TokenIn,
    UserOut,
)

router = APIRouter(prefix="/auth")


def current_user(principal: Annotated[Principal, Depends(authenticate)]) -> Principal:
    if principal.kind != "user":
        raise Forbidden("Sign in as a person to do this. API keys cannot.")
    return principal


CurrentUser = Annotated[Principal, Depends(current_user)]


def account_user(user: CurrentUser) -> Principal:
    """An identity provider vouches for a person inside one organisation. The account itself, which may belong to
    several, is out of its reach."""
    if user.limited_to_org_id:
        raise Forbidden("You signed in through your organization. Sign in with your password to do this.",
                        code="account_session_required")
    return user


AccountUser = Annotated[Principal, Depends(account_user)]
_ip = client_ip


def set_session_cookie(response: Response, token: str) -> None:
    s = get_settings()
    # The browser gets the cookie on the dashboard's origin, which proxies /api. public_url can be an internal name.
    response.set_cookie(SESSION_COOKIE, token, max_age=s.session_hours * 3600, httponly=True, samesite="lax",
                        secure=s.dashboard_url.startswith("https://"), path="/")


_set_cookie = set_session_cookie


def _verification_mail(email: str, token: str) -> None:
    send_email(email, "Confirm your email for OmniQA",
               f"Open this link to confirm your email:\n{get_settings().dashboard_url}/verify-email?token={token}\n\n"
               "It works for two days. If you did not sign up, ignore this message.")


def _reset_mail(email: str) -> None:
    """Runs after the response, so that timing does not show whether the account exists."""
    with system_session() as db:
        user = db.scalar(select(User).where(User.email == service.normalize_email(email), User.disabled_at.is_(None)))
        token = service.issue_token(db, user.id, "password_reset") if user else None
    if token:
        send_email(email, "Reset your OmniQA password",
                   f"Open this link to choose a new password:\n{get_settings().dashboard_url}/reset-password?token={token}"
                   "\n\nIt works once, for one hour. If you did not ask for this, ignore this message.")


@router.post("/register", response_model=UserOut, status_code=201)
def register(body: RegisterIn, request: Request, response: Response, tasks: BackgroundTasks):
    service.rate_limit("register", _ip(request), limit=20, window_seconds=3600)
    with system_session() as db:
        user = service.register(db, body.email, body.password, body.name)
        token = service.start_session(db, user.id, ip=_ip(request), user_agent=request.headers.get("user-agent", ""))
        verify = service.issue_token(db, user.id, "email_verification")
    _set_cookie(response, token)
    tasks.add_task(_verification_mail, user.email, verify)
    return user


@router.post("/login", response_model=UserOut, responses={202: {"model": MfaChallenge}})
def login(body: LoginIn, request: Request, response: Response):
    """202 with a challenge when the account has a second factor. No session exists until that is checked."""
    from ..mfa.service import methods

    service.rate_limit("login-ip", _ip(request), limit=100, window_seconds=900)
    with system_session() as db:
        user = service.check_login(db, body.email, body.password, ip=_ip(request))
        if factors := methods(db, user.id):
            challenge = MfaChallenge(challenge=service.issue_token(db, user.id, "mfa_login"), methods=factors)
            return JSONResponse(challenge.model_dump(), 202)
        token = service.finish_login(db, user, ip=_ip(request), user_agent=request.headers.get("user-agent", ""))
    _set_cookie(response, token)
    return user


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, user: CurrentUser):
    with system_session() as db:
        row = db.scalar(select(UserSession).where(
            UserSession.token_hash == hash_token(request.cookies.get(SESSION_COOKIE, ""))))
        if row:
            row.revoked_at = now()
        service.audit_user(db, user.id, "auth.logout", ip=_ip(request))
    response.delete_cookie(SESSION_COOKIE, path="/")


@router.get("/me", response_model=MeOut)
def me(user: CurrentUser):
    with system_session() as db:
        rows = db.execute(
            select(Organization, Role).where(
                Organization.id == user.limited_to_org_id if user.limited_to_org_id else true()).join(Membership, Membership.organization_id == Organization.id)
            .join(Role, Role.id == Membership.role_id)
            .where(Membership.user_id == user.id, Organization.deleted_at.is_(None)).order_by(Organization.name)
        ).all()
        return MeOut(
            user=UserOut.model_validate(db.get(User, user.id)),
            session=SessionBrief(method=user.method, limited_to_organization_id=user.limited_to_org_id,
                                 mfa=bool(user.mfa_at),
                                 step_up_until=user.step_up_at + STEP_UP if user.step_up_at else None),
            organizations=[
                OrganizationBrief(id=o.id, name=o.name, slug=o.slug, role=r.key, permissions=sorted(r.permissions),
                                  access=access_problem(Policies.of(o.settings), user, r.key) or "ok")
                for o, r in rows])


@router.patch("/me", response_model=UserOut)
def update_me(body: ProfileIn, user: AccountUser):
    with system_session() as db:
        row = db.get(User, user.id)
        row.name = body.name.strip()
        return UserOut.model_validate(row)


@router.post("/password/change", status_code=204)
def change_password(body: ChangePasswordIn, request: Request, user: AccountUser):
    service.rate_limit("change-password", user.id, limit=10, window_seconds=900)
    with system_session() as db:
        row = db.get(User, user.id)
        if not service.verify_password(row, body.current_password):
            raise Invalid("The current password is wrong.", code="invalid_credentials")
        service.set_password(db, row, body.new_password)
        service.revoke_sessions(db, user.id, except_token=request.cookies.get(SESSION_COOKIE))
        service.audit_user(db, user.id, "auth.password_changed", ip=_ip(request))


@router.post("/password-reset", response_model=Accepted, status_code=202)
def forgot_password(body: EmailIn, request: Request, tasks: BackgroundTasks):
    service.rate_limit("forgot-ip", _ip(request), limit=20, window_seconds=3600)
    service.rate_limit("forgot", service.normalize_email(body.email), limit=5, window_seconds=3600)
    tasks.add_task(_reset_mail, body.email)
    return Accepted(message="If that email has an account, a reset link is on its way.")


@router.post("/password-reset/confirm", status_code=204)
def reset_password(body: ResetIn, request: Request):
    service.rate_limit("reset", _ip(request), limit=30, window_seconds=3600)
    with system_session() as db:
        user = service.use_token(db, body.token, "password_reset")  # rolled back if the new password is refused
        service.set_password(db, user, body.password)
        user.email_verified_at = user.email_verified_at or now()
        service.revoke_sessions(db, user.id)
        service.audit_user(db, user.id, "auth.password_reset", ip=_ip(request))


@router.post("/email/verify", status_code=204)
def verify_email(body: TokenIn, request: Request):
    service.rate_limit("verify", _ip(request), limit=30, window_seconds=3600)
    with system_session() as db:
        user = service.use_token(db, body.token, "email_verification")
        user.email_verified_at = user.email_verified_at or now()


@router.post("/email/resend", response_model=Accepted, status_code=202)
def resend_verification(user: AccountUser, tasks: BackgroundTasks):
    service.rate_limit("resend", user.id, limit=5, window_seconds=3600)
    with system_session() as db:
        row = db.get(User, user.id)
        if not row.email_verified_at:
            tasks.add_task(_verification_mail, row.email, service.issue_token(db, row.id, "email_verification"))
    return Accepted(message="Check your inbox for a new link.")


@router.get("/sessions", response_model=PageOut[SessionOut])
def list_sessions(request: Request, user: AccountUser):
    current = hash_token(request.cookies.get(SESSION_COOKIE, ""))
    with system_session() as db:
        rows = db.scalars(select(UserSession).where(
            UserSession.user_id == user.id, UserSession.revoked_at.is_(None), UserSession.expires_at > now(),
        ).order_by(UserSession.created_at.desc()))
        return {"items": [SessionOut(id=r.id, ip=r.ip, user_agent=r.user_agent, created_at=r.created_at,
                                     expires_at=r.expires_at, method=r.method, current=r.token_hash == current) for r in rows]}


@router.delete("/sessions/{session_id}", status_code=204)
def revoke_session(session_id: str, request: Request, user: AccountUser):
    with system_session() as db:
        row = db.scalar(select(UserSession).where(UserSession.id == session_id, UserSession.user_id == user.id))
        if not row:
            raise NotFound("Session not found")
        row.revoked_at = row.revoked_at or now()
        service.audit_user(db, user.id, "auth.session_revoked", ip=_ip(request))
