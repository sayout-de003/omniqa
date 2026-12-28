import re
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select

from ...core.config import get_settings
from ...core.context import Ctx, context, require
from ...core.crypto import hash_token, new_token
from ...core.errors import Conflict, Forbidden, Invalid, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...core.permissions import PERMISSIONS
from ...core.tenancy import system_session
from ...db.models import AuditEvent, Invitation, Membership, Organization, Role, SsoConnection, User, now
from ..auth.router import AccountUser, CurrentUser
from ..notifications.email import email_configured, send_email
from . import service

router = APIRouter()
INVITATION_DAYS = 7


class MemberOut(BaseModel):
    id: str
    user_id: str
    email: str
    name: str
    role_id: str
    role: str = Field(description="Role key")
    role_name: str
    created_at: datetime


class InviteIn(BaseModel):
    email: EmailStr
    role_id: str


class InvitationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    email: str
    role_id: str
    created_at: datetime
    expires_at: datetime


class InvitationCreated(InvitationOut):
    accept_url: str | None = Field(None, description="Only when no email could be sent: pass it on yourself")


class InvitationPreview(BaseModel):
    organization_name: str
    email: str
    role: str
    expires_at: datetime


class AcceptOut(BaseModel):
    organization_id: str


class MemberPatch(BaseModel):
    role_id: str


class RoleIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    permissions: list[str]


class RolePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    permissions: list[str] | None = None


class RoleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    key: str
    name: str
    permissions: list[str]
    built_in: bool


class InvitationToken(BaseModel):
    token: str = Field(max_length=200, repr=False)


# ---------------------------------------------------------------- members
@router.get("/organizations/{organization_id}/members", response_model=PageOut[MemberOut])
def list_members(organization_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("members:read"))]):
    q = (select(Membership, User.email, User.name, Role.key, Role.name).join(User, User.id == Membership.user_id)
         .join(Role, Role.id == Membership.role_id).where(Membership.organization_id == ctx.org_id))
    if page.cursor:
        q = q.where(Membership.id < page.cursor)
    rows = ctx.db.execute(q.order_by(Membership.id.desc()).limit(page.limit + 1)).all()
    items = [MemberOut(id=m.id, user_id=m.user_id, email=email, name=name, role_id=m.role_id, role=key,
                       role_name=label, created_at=m.created_at) for m, email, name, key, label in rows[:page.limit]]
    return {"items": items, "next_cursor": items[-1].id if len(rows) > page.limit else None}


@router.patch("/organizations/{organization_id}/members/{member_id}", status_code=204)
def change_role(organization_id: str, member_id: str, body: MemberPatch,
                ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    membership, old = service.get_membership(ctx, member_id)
    service.require_covers(ctx, old.permissions)
    new = service.assignable_role(ctx, body.role_id)
    if new.id == old.id:
        return
    ctx.need_step_up()
    if new.key != "owner":
        service.protect_last_owner(ctx.db, ctx.org_id, membership)
    membership.role_id = new.id
    ctx.audit("member.role_changed", "membership", member_id, user_id=membership.user_id, old=old.key, new=new.key)


@router.delete("/organizations/{organization_id}/members/{member_id}", status_code=204)
def remove_member(organization_id: str, member_id: str, ctx: Annotated[Ctx, Depends(context, scope="function")]):
    membership, role = service.get_membership(ctx, member_id)
    leaving = ctx.principal.kind == "user" and membership.user_id == ctx.principal.user_id
    if not leaving:
        ctx.need("members:manage")
        service.require_covers(ctx, role.permissions)
    service.remove(ctx, membership)
    ctx.audit("member.left" if leaving else "member.removed", "membership", member_id, user_id=membership.user_id)


# ---------------------------------------------------------------- invitations
def _send_invitation(email: str, organization: str, url: str) -> None:
    send_email(email, f"Join {organization} on OmniQA",
               f"You were invited to join {organization} on OmniQA.\n\nOpen this link to accept:\n{url}\n\n"
               f"It works for {INVITATION_DAYS} days.")


@router.post("/organizations/{organization_id}/members/invite", response_model=InvitationCreated, status_code=201)
def invite(organization_id: str, body: InviteIn, tasks: BackgroundTasks,
           ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    from ..usage.service import check_count_limit

    role = service.assignable_role(ctx, body.role_id)
    email = body.email.strip().lower()
    if ctx.db.scalar(select(Membership.id).join(User, User.id == Membership.user_id).where(
            Membership.organization_id == ctx.org_id, User.email == email)):
        raise Conflict("This person is already a member.", code="already_member")
    open_invitations = select(Invitation).where(
        Invitation.organization_id == ctx.org_id, Invitation.accepted_at.is_(None),
        Invitation.revoked_at.is_(None), Invitation.expires_at > now())
    for old in ctx.db.scalars(open_invitations.where(Invitation.email == email)).all():
        old.revoked_at = now()
    ctx.db.flush()
    pending = ctx.db.scalar(select(func.count()).select_from(open_invitations.subquery()))
    check_count_limit(ctx.db, ctx.org_id, "members", extra=pending)
    token, hashed = new_token("oqi")
    row = Invitation(organization_id=ctx.org_id, email=email, role_id=role.id, token_hash=hashed,
                     invited_by=ctx.principal.user_id, expires_at=now() + timedelta(days=INVITATION_DAYS))
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("member.invited", "invitation", row.id, email=email, role=role.key)
    url = f"{get_settings().dashboard_url}/accept-invitation?token={token}"
    out = InvitationCreated.model_validate(row)
    if email_configured():
        organization = ctx.db.scalar(select(Organization.name).where(Organization.id == ctx.org_id))
        tasks.add_task(_send_invitation, email, organization, url)
    else:
        out.accept_url = url
    return out


@router.get("/organizations/{organization_id}/invitations", response_model=PageOut[InvitationOut])
def list_invitations(organization_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("members:read"))]):
    q = select(Invitation).where(Invitation.organization_id == ctx.org_id, Invitation.accepted_at.is_(None),
                                 Invitation.revoked_at.is_(None), Invitation.expires_at > now())
    return paginate(ctx.db, q, Invitation, page, InvitationOut.model_validate)


@router.delete("/organizations/{organization_id}/invitations/{invitation_id}", status_code=204)
def revoke_invitation(organization_id: str, invitation_id: str,
                      ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    row = ctx.get(Invitation, invitation_id)
    if row.accepted_at:
        raise Conflict("This invitation was already accepted.")
    row.revoked_at = row.revoked_at or now()
    ctx.audit("member.invitation_revoked", "invitation", row.id, email=row.email)


def _open_invitation(db, token: str, *, lock: bool = False) -> tuple[Invitation, Organization, Role]:
    q = (select(Invitation, Organization, Role).join(Organization, Organization.id == Invitation.organization_id)
         .join(Role, Role.id == Invitation.role_id)
         .where(Invitation.token_hash == hash_token(token), Invitation.accepted_at.is_(None),
                Invitation.revoked_at.is_(None), Invitation.expires_at > now(), Organization.deleted_at.is_(None)))
    row = db.execute(q.with_for_update(of=Invitation) if lock else q).first()
    if not row:
        raise NotFound("This invitation has expired, was withdrawn or was already used.", code="invalid_invitation")
    return row[0], row[1], row[2]


@router.post("/auth/invitations/preview", response_model=InvitationPreview)
def preview_invitation(body: InvitationToken):
    with system_session() as db:
        inv, org, role = _open_invitation(db, body.token)
        return InvitationPreview(organization_name=org.name, email=inv.email, role=role.name, expires_at=inv.expires_at)


@router.post("/auth/invitations/accept", response_model=AcceptOut)
def accept_invitation(body: InvitationToken, user: AccountUser):
    with system_session() as db:
        inv, org, role = _open_invitation(db, body.token, lock=True)
        if inv.email != user.email:
            raise Forbidden(f"This invitation is for {inv.email}. Sign in with that email.", code="wrong_account")
        inv.accepted_at = now()
        if not db.scalar(select(Membership.id).where(
                Membership.organization_id == org.id, Membership.user_id == user.id)):
            db.add(Membership(organization_id=org.id, user_id=user.id, role_id=role.id))
        db.add(AuditEvent(organization_id=org.id, actor_type="user", actor_id=user.id, action="member.joined",
                          target_type="invitation", target_id=inv.id, data={"role": role.key}))
        return AcceptOut(organization_id=org.id)


# ---------------------------------------------------------------- roles
@router.get("/permissions", response_model=dict[str, str])
def list_permissions(user: CurrentUser):
    return PERMISSIONS


@router.get("/organizations/{organization_id}/roles", response_model=PageOut[RoleOut])
def list_roles(organization_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("members:read"))]):
    return paginate(ctx.db, select(Role).where(Role.organization_id == ctx.org_id), Role, page, RoleOut.model_validate)


@router.post("/organizations/{organization_id}/roles", response_model=RoleOut, status_code=201)
def create_role(organization_id: str, body: RoleIn, ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    permissions = service.check_permission_names(body.permissions)
    service.require_covers(ctx, permissions)
    key = re.sub(r"[^a-z0-9]+", "_", body.name.lower()).strip("_")[:60]
    if not key:
        raise Invalid("The name needs at least one letter or number.")
    if ctx.db.scalar(select(Role.id).where(Role.organization_id == ctx.org_id, Role.key == key)):
        raise Conflict("A role with this name already exists.")
    role = Role(organization_id=ctx.org_id, key=key, name=body.name.strip(), permissions=permissions)
    ctx.db.add(role)
    ctx.db.flush()
    ctx.audit("role.created", "role", role.id, key=key, permissions=permissions)
    return role


@router.patch("/organizations/{organization_id}/roles/{role_id}", response_model=RoleOut)
def update_role(organization_id: str, role_id: str, body: RolePatch,
                ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    role = ctx.get(Role, role_id)
    if role.key == "owner":
        raise Forbidden("The owner role always has every permission.")
    service.require_covers(ctx, role.permissions)
    if body.permissions is not None:
        permissions = service.check_permission_names(body.permissions)
        service.require_covers(ctx, permissions)
        ctx.audit("role.changed", "role", role.id, key=role.key, old=role.permissions, new=permissions)
        role.permissions = permissions
    if body.name is not None:
        role.name = body.name.strip()
    return role


@router.delete("/organizations/{organization_id}/roles/{role_id}", status_code=204)
def delete_role(organization_id: str, role_id: str, ctx: Annotated[Ctx, Depends(require("members:manage"))]):
    role = ctx.get(Role, role_id)
    if role.built_in:
        raise Conflict("Built-in roles cannot be deleted. Change their permissions instead.")
    service.require_covers(ctx, role.permissions)
    if ctx.db.scalar(select(Membership.id).where(Membership.role_id == role.id).limit(1)):
        raise Conflict("Members still have this role. Give them another one first.")
    if ctx.db.scalar(select(SsoConnection.id).where(SsoConnection.default_role_id == role.id).limit(1)):
        raise Conflict("New members from single sign-on get this role. Choose another one there first.")
    ctx.audit("role.deleted", "role", role.id, key=role.key)
    ctx.db.delete(role)
