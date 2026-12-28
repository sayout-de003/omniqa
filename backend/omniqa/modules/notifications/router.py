import json
import secrets
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import select

from ...core.config import get_settings
from ...core.context import Ctx, require
from ...core.crypto import encrypt
from ...core.errors import Conflict, Invalid, NotFound
from ...core.ids import new_id
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Integration, Membership, NotificationDelivery, User, now
from .safe_http import check_target
from .service import EVENTS, KINDS

router = APIRouter(prefix="/notification-targets")
Event = Annotated[str, Field(pattern=r"^(\*|[a-z_]+\.(\*|[a-z_]+))$", max_length=60)]


class TargetIn(BaseModel):
    kind: Literal["slack", "teams", "webhook", "email"]
    name: str = Field(min_length=1, max_length=120)
    events: list[Event] = Field(min_length=1, max_length=50)
    url: str | None = Field(None, max_length=2000, repr=False, description="slack, teams and webhook. Write-only")
    recipients: list[EmailStr] = Field([], max_length=50, description="email. Members of the organization only")


class TargetPatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    events: list[Event] | None = Field(None, min_length=1, max_length=50)
    enabled: bool | None = None


class TargetOut(BaseModel):
    id: str
    kind: str
    name: str
    state: str
    events: list[str]
    recipients: list[str]
    host: str | None
    created_at: datetime


class TargetCreated(TargetOut):
    signing_secret: str | None = Field(None, description="webhook only. Shown only this once")


class DeliveryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    event: str
    status: str
    attempts: int
    last_error: str
    created_at: datetime


def _out(row: Integration) -> dict:
    return {"id": row.id, "kind": row.kind, "name": row.name, "state": row.state, "events": row.config.get("events", []),
            "recipients": row.config.get("recipients", []), "host": row.config.get("host"), "created_at": row.created_at}


def _target(ctx: Ctx, target_id: str) -> Integration:
    row = ctx.get(Integration, target_id)
    if row.kind not in KINDS:
        raise NotFound("Notification target not found")
    return row


@router.get("/events", response_model=list[str])
def list_event_names(ctx: Annotated[Ctx, Depends(require("org:read"))]):
    return EVENTS


@router.get("", response_model=PageOut[TargetOut])
def list_targets(page: Page, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    q = select(Integration).where(Integration.organization_id == ctx.org_id, Integration.kind.in_(KINDS))
    return paginate(ctx.db, q, Integration, page, _out)


@router.post("", response_model=TargetCreated, status_code=201)
def create_target(body: TargetIn, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = Integration(id=new_id("intg"), organization_id=ctx.org_id, kind=body.kind, name=body.name.strip(),
                      state="connected")
    config, signing_secret = {"events": body.events}, None
    if body.kind == "email":
        wanted = {r.lower() for r in body.recipients}
        members = set(ctx.db.scalars(select(User.email).join(Membership, Membership.user_id == User.id).where(
            Membership.organization_id == ctx.org_id, User.email.in_(wanted))))
        if not wanted or wanted - members:
            raise Invalid("Email can only go to members of the organization.",
                          details={"not_members": sorted(wanted - members)})
        config["recipients"] = sorted(wanted)
    else:
        url = check_target(body.url or "")
        host = urlsplit(url).hostname
        if body.kind == "slack" and host not in ("hooks.slack.com", "hooks.slack-gov.com"):
            raise Invalid("Use the incoming webhook URL from Slack. It starts with https://hooks.slack.com/.")
        if body.kind == "teams":
            if host.endswith("webhook.office.com"):
                raise Invalid("Microsoft has retired this kind of Teams webhook. Create one with Workflows in Teams instead.")
            if not host.endswith((".logic.azure.com", ".api.powerplatform.com")):
                raise Invalid("Use the webhook URL from Workflows in Teams. Its host ends in logic.azure.com or api.powerplatform.com.")
        secret = {"url": url}
        if body.kind == "webhook":
            signing_secret = secret["signing_secret"] = "whsec_" + secrets.token_urlsafe(32)
        config["host"] = host
        row.secret = encrypt(ctx.org_id, f"integration:{row.id}", json.dumps(secret))
    row.config = config
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("notification_target.created", "integration", row.id, kind=row.kind, events=body.events)
    return _out(row) | {"signing_secret": signing_secret}


@router.patch("/{target_id}", response_model=TargetOut)
def update_target(target_id: str, body: TargetPatch, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = _target(ctx, target_id)
    if body.name is not None:
        row.name = body.name.strip()
    if body.events is not None:
        row.config = row.config | {"events": body.events}
    if body.enabled is not None:
        row.state = "connected" if body.enabled else "disabled"
    ctx.audit("notification_target.updated", "integration", row.id, changed=sorted(body.model_fields_set))
    return _out(row)


@router.delete("/{target_id}", status_code=204)
def delete_target(target_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = _target(ctx, target_id)
    ctx.audit("notification_target.deleted", "integration", row.id, kind=row.kind, name=row.name)
    ctx.db.delete(row)


@router.post("/{target_id}/test", response_model=DeliveryOut, status_code=202)
def send_test(target_id: str, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = _target(ctx, target_id)
    if row.state != "connected":
        raise Conflict("Turn the target on first.")
    delivery = NotificationDelivery(organization_id=ctx.org_id, integration_id=row.id, event="test", payload={
        "event": "test", "title": "Test notification", "body": "OmniQA can reach this target.",
        "url": get_settings().dashboard_url, "data": {}, "at": now().isoformat()})
    ctx.db.add(delivery)
    ctx.db.flush()
    return delivery


@router.get("/{target_id}/deliveries", response_model=PageOut[DeliveryOut])
def list_deliveries(target_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("integrations:manage"))]):
    row = _target(ctx, target_id)
    return paginate(ctx.db, select(NotificationDelivery).where(NotificationDelivery.integration_id == row.id),
                    NotificationDelivery, page, DeliveryOut.model_validate)
