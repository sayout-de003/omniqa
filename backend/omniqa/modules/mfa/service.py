"""Second factors: TOTP, passkeys and recovery codes. These tables belong to accounts, so callers use a system session.

Wrong codes are counted in PostgreSQL and not only in Redis: this limit must hold when Redis is down.
"""

import json
import secrets
import time
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

import pyotp
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from ...core.client_ip import parse
from ...core.config import get_settings
from ...core.crypto import decrypt, encrypt, hash_token, same
from ...core.errors import Conflict, Invalid, RateLimited, Unavailable
from ...db.models import OneTimeToken, Passkey, RecoveryCode, User, UserMfa, now
from ..auth.service import audit_user, issue_token

STEP_SECONDS = 30
MAX_FAILURES = 5
LOCK_MINUTES = 15
RECOVERY_CODES = 10
MAX_PASSKEYS = 10
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def _row(db: Session, user_id: str, *, lock: bool = False) -> UserMfa | None:
    q = select(UserMfa).where(UserMfa.user_id == user_id)
    return db.scalar(q.with_for_update().execution_options(populate_existing=True) if lock else q)


def _locked_row(db: Session, user_id: str) -> UserMfa:
    """The account row is locked first, so that two requests cannot both create the MFA row."""
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    row = _row(db, user_id, lock=True)
    if row is None:
        row = UserMfa(user_id=user_id)
        db.add(row)
        db.flush()
    return row


def passkeys(db: Session, user_id: str) -> list[Passkey]:
    return list(db.scalars(select(Passkey).where(Passkey.user_id == user_id).order_by(Passkey.id)))


def recovery_codes_left(db: Session, user_id: str) -> int:
    return db.scalar(select(func.count()).select_from(RecoveryCode).where(
        RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None)))


def methods(db: Session, user_id: str) -> list[str]:
    """Empty when the account has no second factor. Recovery codes alone do not count as one."""
    row = _row(db, user_id)
    out = ["totp"] if row and row.totp_confirmed_at else []
    if db.scalar(select(Passkey.id).where(Passkey.user_id == user_id).limit(1)):
        out.append("passkey")
    return [*out, "recovery_code"] if out and recovery_codes_left(db, user_id) else out


# ---------------------------------------------------------------- TOTP and recovery codes
def begin_totp(db: Session, user: User) -> tuple[str, str]:
    row = _locked_row(db, user.id)
    if row.totp_confirmed_at:
        raise Conflict("An authenticator app is already set up. Remove it first.", code="already_enrolled")
    secret = pyotp.random_base32()
    row.secret = encrypt(user.id, f"totp:{user.id}", secret)
    return secret, pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name="OmniQA")


def matching_step(secret: str, code: str, last_step: int | None, at: float | None = None) -> int | None:
    """The time step this code belongs to, one step of clock drift allowed. Steps up to the last used one are refused."""
    current = int((at or time.time()) // STEP_SECONDS)
    totp = pyotp.TOTP(secret, interval=STEP_SECONDS)
    for step in (current, current - 1, current + 1):
        if same(totp.generate_otp(step), code) and (last_step is None or step > last_step):
            return step
    return None


def confirm_totp(db: Session, user_id: str, code: str) -> list[str] | None:
    """Returns recovery codes when this is the first factor."""
    first = not methods(db, user_id)
    row = _locked_row(db, user_id)
    if not row.secret or row.totp_confirmed_at:
        raise Conflict("Start the setup of the authenticator app first.")
    _check_lock(row)
    step = matching_step(decrypt(user_id, f"totp:{user_id}", row.secret), _clean(code), None)
    if step is None:
        _fail(db, row)
    row.totp_confirmed_at, row.last_step, row.failed_attempts = now(), step, 0
    db.flush()
    return new_recovery_codes(db, user_id) if first else None


def new_recovery_codes(db: Session, user_id: str) -> list[str]:
    db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))
    codes = ["-".join("".join(secrets.choice(_ALPHABET) for _ in range(4)) for _ in range(4)) for _ in range(RECOVERY_CODES)]
    db.add_all([RecoveryCode(user_id=user_id, code_hash=_recovery_hash(user_id, c)) for c in codes])
    db.flush()
    return codes


def _recovery_hash(user_id: str, code: str) -> str:
    return hash_token(f"{user_id}:{_clean(code)}")


def _clean(code: str) -> str:
    return "".join(c for c in code.lower() if c.isascii() and c.isalnum())


def _check_lock(row: UserMfa) -> None:
    if row.locked_until and row.locked_until > now():
        raise RateLimited("Too many wrong codes. Wait 15 minutes and try again.", code="mfa_locked")


def _fail(db: Session, row: UserMfa) -> None:
    """Commits, so that the attempt counts despite the error."""
    row.failed_attempts += 1
    if row.failed_attempts >= MAX_FAILURES:
        row.failed_attempts, row.locked_until = 0, now() + timedelta(minutes=LOCK_MINUTES)
        audit_user(db, row.user_id, "auth.mfa_locked")
    db.commit()
    raise Invalid("That code is not right, or it was already used.", code="invalid_code")


def check_code(db: Session, user_id: str, code: str) -> str:
    """Accepts a TOTP or recovery code once. Returns which of them it was."""
    row = _locked_row(db, user_id)
    _check_lock(row)
    clean = _clean(code)
    if len(clean) == 6 and row.totp_confirmed_at:
        step = matching_step(decrypt(user_id, f"totp:{user_id}", row.secret), clean, row.last_step)
        if step is not None:
            row.last_step, row.failed_attempts = step, 0
            return "totp"
    elif methods(db, user_id) and db.scalar(update(RecoveryCode).where(
            RecoveryCode.user_id == user_id, RecoveryCode.code_hash == _recovery_hash(user_id, clean),
            RecoveryCode.used_at.is_(None)).values(used_at=now()).returning(RecoveryCode.id)):
        row.failed_attempts = 0
        audit_user(db, user_id, "auth.recovery_code_used", left=recovery_codes_left(db, user_id))
        return "recovery_code"
    _fail(db, row)


def remove_totp(db: Session, user_id: str) -> None:
    row = _locked_row(db, user_id)
    row.secret = row.totp_confirmed_at = row.last_step = None
    _forget_codes_without_factor(db, user_id)


def _forget_codes_without_factor(db: Session, user_id: str) -> None:
    db.flush()
    if not methods(db, user_id):
        db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))


def reset(db: Session, user_id: str) -> None:
    db.execute(delete(UserMfa).where(UserMfa.user_id == user_id))
    db.execute(delete(Passkey).where(Passkey.user_id == user_id))
    db.execute(delete(RecoveryCode).where(RecoveryCode.user_id == user_id))


# ---------------------------------------------------------------- passkeys
def relying_party() -> tuple[str, str]:
    """(RP id, origin). A passkey is bound to the dashboard's host name, so phishing sites cannot use it."""
    u = urlsplit(get_settings().dashboard_url)
    if not u.hostname or parse(u.hostname) or not (u.scheme == "https" or u.hostname == "localhost"):
        raise Unavailable("Passkeys need the dashboard on an https:// address with a host name.", code="passkeys_unavailable")
    return u.hostname, f"{u.scheme}://{u.netloc}"


def _descriptors(db: Session, user_id: str) -> list[PublicKeyCredentialDescriptor]:
    return [PublicKeyCredentialDescriptor(id=base64url_to_bytes(p.credential_id)) for p in passkeys(db, user_id)]


def registration_options(db: Session, user: User) -> dict[str, Any]:
    rp_id, _ = relying_party()
    return json.loads(options_to_json(generate_registration_options(
        rp_id=rp_id, rp_name="OmniQA", user_name=user.email, user_id=user.id.encode(), user_display_name=user.name or user.email,
        challenge=issue_token(db, user.id, "passkey_register").encode(), exclude_credentials=_descriptors(db, user.id),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.DISCOURAGED, user_verification=UserVerificationRequirement.PREFERRED))))


def _take_challenge(db: Session, user_id: str, credential: dict[str, Any], purpose: str) -> bytes:
    """The challenge is a single-use token of this account. The library then checks that the authenticator signed it."""
    try:
        client = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))
        challenge = base64url_to_bytes(client["challenge"])
        token_hash = hash_token(challenge.decode("ascii"))
    except (KeyError, TypeError, ValueError, AttributeError):
        raise Invalid("The passkey answer is not readable.", code="invalid_passkey") from None
    used = db.scalar(update(OneTimeToken).where(
        OneTimeToken.token_hash == token_hash, OneTimeToken.user_id == user_id, OneTimeToken.purpose == purpose,
        OneTimeToken.used_at.is_(None), OneTimeToken.expires_at > now()).values(used_at=now()).returning(OneTimeToken.id))
    if not used:
        raise Invalid("This passkey request has expired. Try again.", code="invalid_passkey")
    return challenge


def add_passkey(db: Session, user_id: str, name: str, credential: dict[str, Any]) -> tuple[Passkey, list[str] | None]:
    rp_id, origin = relying_party()
    first = not methods(db, user_id)
    _locked_row(db, user_id)
    if len(passkeys(db, user_id)) >= MAX_PASSKEYS:
        raise Conflict(f"An account can have {MAX_PASSKEYS} passkeys.")
    challenge = _take_challenge(db, user_id, credential, "passkey_register")
    try:
        v = verify_registration_response(credential=credential, expected_challenge=challenge, expected_rp_id=rp_id,
                                         expected_origin=origin)
    except (WebAuthnException, ValueError, TypeError, KeyError):
        raise Invalid("The passkey could not be checked. Try again.", code="invalid_passkey") from None
    credential_id = bytes_to_base64url(v.credential_id)
    if db.scalar(select(Passkey.id).where(Passkey.credential_id == credential_id)):
        raise Conflict("This passkey is already in use.")
    row = Passkey(user_id=user_id, name=name.strip(), credential_id=credential_id,
                  public_key=bytes_to_base64url(v.credential_public_key), sign_count=v.sign_count)
    db.add(row)
    db.flush()
    return row, new_recovery_codes(db, user_id) if first else None


def authentication_options(db: Session, user_id: str, purpose: str) -> dict[str, Any]:
    allowed = _descriptors(db, user_id)
    if not allowed:
        raise Conflict("This account has no passkey.")
    return json.loads(options_to_json(generate_authentication_options(
        rp_id=relying_party()[0], challenge=issue_token(db, user_id, purpose).encode(), allow_credentials=allowed)))


def check_passkey(db: Session, user_id: str, credential: dict[str, Any], purpose: str) -> None:
    rp_id, origin = relying_party()
    challenge = _take_challenge(db, user_id, credential, purpose)
    row = db.scalar(select(Passkey).where(
        Passkey.user_id == user_id, Passkey.credential_id == str(credential.get("id", ""))).with_for_update())
    try:
        if row is None:
            raise ValueError("unknown credential")
        v = verify_authentication_response(
            credential=credential, expected_challenge=challenge, expected_rp_id=rp_id, expected_origin=origin,
            credential_public_key=base64url_to_bytes(row.public_key), credential_current_sign_count=row.sign_count)
    except (WebAuthnException, ValueError, TypeError, KeyError):
        db.commit()  # the challenge stays used
        raise Invalid("The passkey could not be checked. Try again.", code="invalid_passkey") from None
    row.sign_count, row.last_used_at = v.new_sign_count, now()


def remove_passkey(db: Session, user_id: str, passkey_id: str) -> bool:
    gone = db.scalar(delete(Passkey).where(Passkey.id == passkey_id, Passkey.user_id == user_id).returning(Passkey.id))
    _forget_codes_without_factor(db, user_id)
    return bool(gone)
