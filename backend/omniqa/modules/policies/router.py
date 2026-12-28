"""Rules an organisation sets for itself (core/policies.py), and its own encryption key."""

import json
from collections import Counter
from datetime import datetime
from typing import Annotated

import structlog
from fastapi import APIRouter, BackgroundTasks, Depends
from omniqa_contracts.enums import Autonomy
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select, update

from ...core import customer_keys, rotation
from ...core.config import get_settings
from ...core.context import Ctx, require
from ...core.crypto import current_prefix
from ...core.errors import Conflict, Invalid, Unavailable
from ...core.permissions import PERMISSIONS
from ...core.policies import LEVELS, Policies
from ...core.tenancy import system_session
from ...db.models import (
    AuditEvent,
    Membership,
    Organization,
    OrganizationKey,
    Passkey,
    Project,
    Role,
    SsoConnection,
    UserMfa,
)
from ..members.service import require_covers
from ..usage.service import lock, require_feature

log = structlog.get_logger()
router = APIRouter(prefix="/organizations/{organization_id}")
Manager = Annotated[Ctx, Depends(require("org:manage"))]


class PoliciesPatch(BaseModel):
    """Only the given fields change. null for session_hours removes the limit."""

    model_config = {"extra": "forbid"}
    mfa_required: bool | None = None
    sso_required: bool | None = None
    ip_allowlist: list[str] | None = Field(None, max_length=200)
    max_autonomy: Autonomy | None = None
    session_hours: int | None = None
    retention_min_days: int | None = None
    retention_max_days: int | None = None


class PoliciesOut(Policies):
    your_ip: str = Field(description="The address this request came from, as the rules see it")


@router.get("/policies", response_model=PoliciesOut)
def get_policies(organization_id: str, ctx: Annotated[Ctx, Depends(require("org:read"))]):
    org = ctx.db.get(Organization, ctx.org_id)
    return PoliciesOut(**Policies.of(org.settings).model_dump(), your_ip=ctx.ip)


@router.patch("/policies", response_model=PoliciesOut)
def update_policies(organization_id: str, body: PoliciesPatch, ctx: Manager):
    ctx.need_person()
    org = ctx.db.scalar(select(Organization).where(Organization.id == ctx.org_id).with_for_update())
    old = Policies.of(org.settings)
    changes = {k: v for k, v in body.model_dump(exclude_unset=True, mode="json").items()
               if v is not None or k == "session_hours"}
    try:
        new = Policies.model_validate(old.model_dump(mode="json") | changes)
    except ValidationError as e:
        raise Invalid("Some policies are not valid.", details=[
            {"loc": ["body", *x["loc"]], "message": x["msg"].removeprefix("Value error, "), "type": x["type"]}
            for x in e.errors()]) from None
    if new.ip_allowlist and new.ip_allowlist != old.ip_allowlist:
        require_feature(ctx.db, ctx.org_id, "ip_rules")
        if not new.allows_ip(ctx.ip):
            raise Invalid(f"These ranges leave out your own address, {ctx.ip}. You would lock yourself out.",
                          code="would_lock_you_out", details={"your_ip": ctx.ip})
    if new.mfa_required and not old.mfa_required and ctx.principal.method != "sso" and not ctx.principal.mfa_at:
        raise Invalid("Set up MFA for yourself first. Otherwise you would lock yourself out.", code="would_lock_you_out")
    if new.sso_required and not old.sso_required:
        _check_sso_can_be_required(ctx)
    org.settings = org.settings | {"policies": new.model_dump(mode="json")}
    too_high = LEVELS[LEVELS.index(new.max_autonomy) + 1:]
    lowered = ctx.db.scalars(update(Project).where(
        Project.organization_id == ctx.org_id, Project.autonomy.in_(too_high)).values(autonomy=new.max_autonomy)
        .returning(Project.id)).all() if too_high else []
    org.retention_days = min(max(org.retention_days, new.retention_min_days), new.retention_max_days)
    before = old.model_dump(mode="json")
    ctx.audit("organization.policies_changed", "organization", ctx.org_id, projects_lowered=list(lowered),
              changed={k: {"old": before[k], "new": v} for k, v in new.model_dump(mode="json").items() if v != before[k]})
    return PoliciesOut(**new.model_dump(), your_ip=ctx.ip)


def _check_sso_can_be_required(ctx: Ctx) -> None:
    if not ctx.db.scalar(select(SsoConnection.id).where(SsoConnection.organization_id == ctx.org_id, SsoConnection.enabled)):
        raise Conflict("Turn on a single sign-on connection first.", code="sso_not_ready")
    with system_session() as db:
        owners = select(Membership.user_id).join(Role, Role.id == Membership.role_id).where(
            Membership.organization_id == ctx.org_id, Role.key == "owner")
        ready = db.scalar(select(UserMfa.id).where(UserMfa.user_id.in_(owners), UserMfa.totp_confirmed_at.is_not(None)).limit(1)) \
            or db.scalar(select(Passkey.id).where(Passkey.user_id.in_(owners)).limit(1))
    if not ready:
        raise Conflict("At least one owner needs MFA first. With a password and MFA, owners can still sign in if the identity "
                       "provider fails.", code="owner_needs_mfa")


# ---------------------------------------------------------------- customer-managed key
class KeyIn(BaseModel):
    key_arn: str = Field(max_length=300, examples=["arn:aws:kms:ap-south-1:111122223333:key/1234abcd-..."])


class KeyOut(BaseModel):
    available: bool = Field(description="False when this server does not offer customer-managed keys")
    active: bool
    key_arn: str | None
    since: datetime | None
    reencrypting: int = Field(description="Stored secrets that still use another key")
    required_policy: str = Field(description="Statement for the key policy in AWS")


def _policy(org_id: str) -> str:
    return json.dumps({"Sid": "OmniQA", "Effect": "Allow", "Principal": {"AWS": "<the AWS role that OmniQA runs as>"},
                       "Action": ["kms:GenerateDataKey", "kms:Decrypt"], "Resource": "*",
                       "Condition": {"StringEquals": {"kms:EncryptionContext:omniqa:organization": org_id}}}, indent=2)


def _key_out(ctx: Ctx) -> KeyOut:
    on = get_settings().customer_keys != "none"
    row = ctx.db.scalar(select(OrganizationKey).where(OrganizationKey.organization_id == ctx.org_id, OrganizationKey.active))
    left: Counter = rotation.remaining(ctx.org_id) if on else Counter()
    if on:
        left.pop(current_prefix(ctx.org_id), None)
    return KeyOut(available=on, active=row is not None, key_arn=row.key_ref if row else None,
                  since=row.created_at if row else None, reencrypting=sum(left.values()), required_policy=_policy(ctx.org_id))


def _reencrypt(org_id: str) -> None:
    """After the response. If it is interrupted, the endpoint below or `omniqa.admin rotate-keys` finishes it."""
    changed = failed = 0
    for _, c, f in rotation.reencrypt(org_id):
        changed, failed = changed + c, failed + f
    log.info("organization_reencrypted", organization_id=org_id, changed=changed, failed=failed)
    with system_session() as db:
        db.add(AuditEvent(organization_id=org_id, actor_type="system", actor_id="encryption", action="encryption_key.reencrypted",
                          target_type="organization", target_id=org_id, data={"changed": changed, "failed": failed}))


def _key_manager(ctx: Ctx) -> None:
    ctx.need_person()
    require_covers(ctx, PERMISSIONS)  # a wrong key makes every stored credential unreadable
    if get_settings().customer_keys == "none":
        raise Unavailable("Customer-managed keys are not available on this server.", code="customer_keys_unavailable")


@router.get("/encryption-key", response_model=KeyOut)
def get_key(organization_id: str, ctx: Manager):
    return _key_out(ctx)


@router.put("/encryption-key", response_model=KeyOut, status_code=202)
def use_own_key(organization_id: str, body: KeyIn, tasks: BackgroundTasks, ctx: Manager):
    """Protects this organization's stored credentials with your AWS KMS key. Turn the key off in AWS and OmniQA cannot
    read them any more, within five minutes."""
    _key_manager(ctx)
    require_feature(ctx.db, ctx.org_id, "customer_keys")
    if not customer_keys.ARN.fullmatch(body.key_arn):
        raise Invalid("Give the full ARN of a KMS key: arn:aws:kms:<region>:<account>:key/<id>.")
    wrapped = customer_keys.wrap_new_key(ctx.org_id, body.key_arn)
    lock(ctx.db, ctx.org_id, "encryption-key")
    _retire(ctx)
    row = OrganizationKey(organization_id=ctx.org_id, key_ref=body.key_arn, wrapped_key=wrapped)
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("encryption_key.set", "organization_key", row.id, key_arn=body.key_arn)
    ctx.db.commit()
    tasks.add_task(_reencrypt, ctx.org_id)
    return _key_out(ctx)


@router.post("/encryption-key/reencrypt", response_model=KeyOut, status_code=202)
def reencrypt_now(organization_id: str, tasks: BackgroundTasks, ctx: Manager):
    _key_manager(ctx)
    tasks.add_task(_reencrypt, ctx.org_id)
    return _key_out(ctx)


@router.delete("/encryption-key", response_model=KeyOut, status_code=202)
def stop_own_key(organization_id: str, tasks: BackgroundTasks, ctx: Manager):
    """Goes back to OmniQA's key. Keep the KMS key working until `reencrypting` is 0."""
    _key_manager(ctx)
    lock(ctx.db, ctx.org_id, "encryption-key")
    _retire(ctx)
    ctx.audit("encryption_key.removed", "organization", ctx.org_id)
    ctx.db.commit()
    tasks.add_task(_reencrypt, ctx.org_id)
    return _key_out(ctx)


def _retire(ctx: Ctx) -> None:
    ctx.db.execute(update(OrganizationKey).where(OrganizationKey.organization_id == ctx.org_id, OrganizationKey.active)
                   .values(active=False))
