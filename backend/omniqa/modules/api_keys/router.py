from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.crypto import new_token
from ...core.errors import Invalid
from ...core.pagination import Page, PageOut, paginate
from ...db.models import ApiKey, now
from ..members.service import check_permission_names, require_covers

router = APIRouter(prefix="/api-keys")


class ApiKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scopes: list[str] = Field(min_length=1)
    expires_in_days: int | None = Field(90, ge=1, le=730, description="null = does not expire")


class ApiKeyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    token_hint: str
    scopes: list[str]
    created_by: str
    created_at: datetime
    expires_at: datetime | None
    last_used_at: datetime | None
    revoked_at: datetime | None


class ApiKeyCreated(ApiKeyOut):
    token: str = Field(description="Shown only this once")


@router.get("", response_model=PageOut[ApiKeyOut])
def list_keys(page: Page, ctx: Annotated[Ctx, Depends(require("apikeys:manage"))]):
    return paginate(ctx.db, select(ApiKey).where(ApiKey.organization_id == ctx.org_id), ApiKey, page,
                    ApiKeyOut.model_validate)


@router.post("", response_model=ApiKeyCreated, status_code=201)
def create_key(body: ApiKeyIn, ctx: Annotated[Ctx, Depends(require("apikeys:manage"))]):
    """A key never gets more than its creator has, and loses what the creator later loses."""
    ctx.need_step_up()
    scopes = check_permission_names(body.scopes)
    require_covers(ctx, scopes)
    if ctx.principal.kind == "api_key" and "apikeys:manage" in scopes:
        raise Invalid("A key cannot create another key that manages keys.")
    token, hashed = new_token("oq")
    row = ApiKey(organization_id=ctx.org_id, name=body.name.strip(), token_hash=hashed, token_hint=token[-4:],
                 scopes=scopes, created_by=ctx.principal.user_id,
                 expires_at=now() + timedelta(days=body.expires_in_days) if body.expires_in_days else None)
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("api_key.created", "api_key", row.id, name=row.name, scopes=scopes)
    return ApiKeyCreated(**ApiKeyOut.model_validate(row).model_dump(), token=token)


@router.delete("/{key_id}", status_code=204)
def revoke_key(key_id: str, ctx: Annotated[Ctx, Depends(require("apikeys:manage"))]):
    row = ctx.get(ApiKey, key_id)
    row.revoked_at = row.revoked_at or now()
    ctx.audit("api_key.revoked", "api_key", row.id, name=row.name)
