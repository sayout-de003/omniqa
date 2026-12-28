"""Accounts and sessions. These tables are not tenant-owned, so everything here runs in a system session."""

import hashlib
from datetime import datetime, timedelta

import redis
import structlog
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.crypto import hash_token, new_token
from ...core.errors import Conflict, Invalid, RateLimited, Unauthenticated
from ...core.events import redis_client
from ...db.models import AuditEvent, Membership, OneTimeToken, User, UserSession, now

log = structlog.get_logger()
_hasher = PasswordHasher()
# Verified when the account does not exist, so that response time does not reveal it.
_DUMMY = _hasher.hash("no such account")

MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15
TOKEN_LIFETIME = {"password_reset": timedelta(hours=1), "email_verification": timedelta(days=2),
                  "mfa_login": timedelta(minutes=5), "passkey_register": timedelta(minutes=5),
                  "passkey_login": timedelta(minutes=5), "passkey_step_up": timedelta(minutes=5)}
_COMMON = {"password1234", "123456789012", "qwertyuiop12", "administrator", "letmeinplease", "passwordpassword"}


def rate_limit(bucket: str, subject: str, *, limit: int, window_seconds: int) -> None:
    """Fixed window. If Redis is down requests are allowed; account lockout in PostgreSQL still applies."""
    key = f"rl:{bucket}:{hashlib.sha256(subject.encode()).hexdigest()[:32]}"
    try:
        with redis_client().pipeline() as p:  # one step: a counter that lost its end would lock people out for good
            n = p.set(key, 0, ex=window_seconds, nx=True).incr(key).execute()[1]
    except redis.RedisError as e:
        log.warning("rate_limit_unavailable", error=str(e))
        return
    if n > limit:
        raise RateLimited("Too many attempts. Wait a few minutes and try again.")


def normalize_email(email: str) -> str:
    return email.strip().lower()


def check_password_policy(password: str, email: str) -> None:
    if len(password) < 12:
        raise Invalid("Use a password of at least 12 characters.", code="weak_password")
    if len(password) > 256:
        raise Invalid("Use a password of at most 256 characters.", code="weak_password")
    p = password.lower()
    if p in _COMMON or len(set(p)) < 5 or p in (email, email.split("@")[0]):
        raise Invalid("This password is too easy to guess.", code="weak_password")


def register(db: Session, email: str, password: str, name: str) -> User:
    email = normalize_email(email)
    check_password_policy(password, email)
    if db.scalar(select(User.id).where(User.email == email)):
        raise Conflict("An account with this email already exists.", code="email_taken")
    user = User(email=email, name=name.strip(), password_hash=_hasher.hash(password))
    db.add(user)
    db.flush()
    return user


def verify_password(user: User | None, password: str) -> bool:
    try:
        return _hasher.verify(user.password_hash if user and user.password_hash else _DUMMY, password) and bool(
            user and user.password_hash)
    except (VerifyMismatchError, InvalidHashError):
        return False


def check_login(db: Session, email: str, password: str, *, ip: str) -> User:
    """Commits, so that a failed attempt is counted despite the error. A second factor, if any, is still to come."""
    user = db.scalar(select(User).where(User.email == normalize_email(email)).with_for_update())
    ok = verify_password(user, password)
    locked = bool(user and user.locked_until and user.locked_until > now())
    if not ok or locked or user.disabled_at:
        if user and not ok and not locked:
            user.failed_logins += 1
            if user.failed_logins >= MAX_FAILED_LOGINS:
                user.locked_until, user.failed_logins = now() + timedelta(minutes=LOCK_MINUTES), 0
                audit_user(db, user.id, "auth.account_locked", ip=ip)
        db.commit()
        # The same answer in every case, so that it does not reveal which accounts exist or are locked.
        raise Unauthenticated("The email or password is wrong, or the account is locked for a short time.",
                              code="invalid_credentials")
    user.failed_logins, user.locked_until = 0, None
    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = _hasher.hash(password)
    return user


def finish_login(db: Session, user: User, *, ip: str, user_agent: str, mfa: bool = False) -> str:
    token = start_session(db, user.id, ip=ip, user_agent=user_agent, mfa=mfa)
    audit_user(db, user.id, "auth.login", ip=ip, method="password", mfa=mfa)
    return token


def start_session(db: Session, user_id: str, *, ip: str, user_agent: str, mfa: bool = False,
                  sso_org_id: str | None = None, proved_at: datetime | None = None) -> str:
    """`proved_at` is when the identity provider last saw the person. A password login proves it now."""
    token, hashed = new_token("oqs")
    t = now()
    db.add(UserSession(user_id=user_id, token_hash=hashed, ip=ip[:64], user_agent=user_agent[:300],
                       method="sso" if sso_org_id else "password", limited_to_org_id=sso_org_id,
                       mfa_at=t if mfa else None, step_up_at=proved_at if sso_org_id else t,
                       expires_at=t + timedelta(hours=get_settings().session_hours)))
    return token


def revoke_sessions(db: Session, user_id: str, *, except_token: str | None = None) -> None:
    q = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if except_token:
        q = q.where(UserSession.token_hash != hash_token(except_token))
    db.execute(q.values(revoked_at=now()))


def claim_unverified(db: Session, user: User) -> None:
    """An organisation that owns the mailbox's domain vouches for this person. If nobody ever proved to own the mailbox,
    whoever registered the address may be someone else, who would then share the account. Take their access away."""
    if user.email_verified_at:
        return
    from ..mfa.service import reset

    user.email_verified_at, user.password_hash = now(), None
    reset(db, user.id)
    revoke_sessions(db, user.id)


def issue_token(db: Session, user_id: str, purpose: str) -> str:
    """A new token replaces earlier unused ones."""
    db.execute(update(OneTimeToken).where(
        OneTimeToken.user_id == user_id, OneTimeToken.purpose == purpose, OneTimeToken.used_at.is_(None),
    ).values(used_at=now()))
    token, hashed = new_token("oqt")
    db.add(OneTimeToken(user_id=user_id, purpose=purpose, token_hash=hashed,
                        expires_at=now() + TOKEN_LIFETIME[purpose]))
    return token


def peek_token(db: Session, token: str, purpose: str) -> User:
    """Who the token is for, without using it up."""
    user = db.scalar(select(User).join(OneTimeToken, OneTimeToken.user_id == User.id).where(
        OneTimeToken.token_hash == hash_token(token), OneTimeToken.purpose == purpose,
        OneTimeToken.used_at.is_(None), OneTimeToken.expires_at > now(), User.disabled_at.is_(None)))
    if not user:
        raise Unauthenticated("This sign-in took too long. Start again.", code="invalid_token")
    return user


def use_token(db: Session, token: str, purpose: str) -> User:
    # One UPDATE, so that two simultaneous requests cannot both use the token.
    user_id = db.scalar(update(OneTimeToken).where(
        OneTimeToken.token_hash == hash_token(token), OneTimeToken.purpose == purpose,
        OneTimeToken.used_at.is_(None), OneTimeToken.expires_at > now(),
    ).values(used_at=now()).returning(OneTimeToken.user_id))
    if not user_id:
        raise Invalid("This link has expired or was already used.", code="invalid_token")
    return db.get(User, user_id)


def set_password(db: Session, user: User, password: str) -> None:
    check_password_policy(password, user.email)
    user.password_hash = _hasher.hash(password)
    user.failed_logins, user.locked_until = 0, None


def audit_user(db: Session, user_id: str, action: str, *, ip: str = "", **data) -> None:
    """Account events have no organisation of their own: record them in each one the user belongs to."""
    for org_id in db.scalars(select(Membership.organization_id).where(Membership.user_id == user_id)).all():
        db.add(AuditEvent(organization_id=org_id, actor_type="user", actor_id=user_id, action=action,
                          target_type="user", target_id=user_id, ip=ip, data=data))
