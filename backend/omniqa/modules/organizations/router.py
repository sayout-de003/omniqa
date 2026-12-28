from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, Principal, authenticate, require
from ...core.errors import Invalid
from ...core.pagination import PageOut
from ...core.policies import Policies
from ...core.tenancy import system_session
from ...db.models import Membership, Organization
from ..auth.router import AccountUser
from . import service

router = APIRouter(prefix="/organizations")


class OrganizationIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class OrganizationPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    retention_days: int | None = Field(None, ge=1, le=3650)


class OrganizationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    slug: str
    retention_days: int
    created_at: datetime


class DeleteIn(BaseModel):
    confirm_name: str = Field(description="The organization's exact name")


@router.post("", response_model=OrganizationOut, status_code=201)
def create_organization(body: OrganizationIn, user: AccountUser):
    with system_session() as db:
        return OrganizationOut.model_validate(service.create(db, name=body.name.strip(), user_id=user.id))


@router.get("", response_model=PageOut[OrganizationOut])
def list_organizations(principal: Annotated[Principal, Depends(authenticate)]):
    with system_session() as db:
        q = (select(Organization).join(Membership, Membership.organization_id == Organization.id)
             .where(Membership.user_id == principal.user_id, Organization.deleted_at.is_(None)))
        if principal.org_id:
            q = q.where(Organization.id == principal.org_id)
        if principal.limited_to_org_id:
            q = q.where(Organization.id == principal.limited_to_org_id)
        return {"items": [OrganizationOut.model_validate(o) for o in db.scalars(q.order_by(Organization.name))]}


def _own(ctx: Ctx) -> Organization:
    return ctx.db.scalar(select(Organization).where(Organization.id == ctx.org_id))


@router.get("/{organization_id}", response_model=OrganizationOut)
def get_organization(organization_id: str, ctx: Annotated[Ctx, Depends(require("org:read"))]):
    return _own(ctx)


@router.patch("/{organization_id}", response_model=OrganizationOut)
def update_organization(organization_id: str, body: OrganizationPatch,
                        ctx: Annotated[Ctx, Depends(require("org:manage"))]):
    org = _own(ctx)
    changes = body.model_dump(exclude_none=True)
    if body.retention_days is not None:
        Policies.of(org.settings).check_retention(body.retention_days)
    for k, v in changes.items():
        setattr(org, k, v)
    ctx.audit("organization.updated", "organization", org.id, **changes)
    return org


@router.get("/{organization_id}/export")
def export_organization(organization_id: str, ctx: Annotated[Ctx, Depends(require("org:delete"))]):
    ctx.need_step_up()
    ctx.audit("organization.exported", "organization", ctx.org_id)
    return StreamingResponse(service.export(ctx.org_id), media_type="application/x-ndjson", headers={
        "Content-Disposition": f'attachment; filename="{ctx.org_id}.ndjson"'})


@router.delete("/{organization_id}", status_code=204)
def delete_organization(organization_id: str, body: DeleteIn, ctx: Annotated[Ctx, Depends(require("org:delete"))]):
    ctx.need_step_up()
    org = _own(ctx)
    if body.confirm_name != org.name:
        raise Invalid("Type the organization's exact name to delete it.", code="confirmation_mismatch")
    ctx.audit("organization.deleted", "organization", org.id)
    service.soft_delete(ctx.db, org)
