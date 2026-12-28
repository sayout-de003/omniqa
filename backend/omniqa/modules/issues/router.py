from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from omniqa_contracts.enums import FindingClassification
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Finding, Integration, IssueLink
from ..integrations.connections import endpoint_url
from . import service

router = APIRouter()
Manager = Annotated[Ctx, Depends(require("integrations:manage"))]
Writer = Annotated[Ctx, Depends(require("findings:write"))]


class TrackerIn(BaseModel):
    kind: Literal["jira", "linear"]
    token: str = Field(min_length=8, max_length=1000, repr=False, description="Atlassian API token or Linear API key. Write-only")
    site: str | None = Field(None, max_length=200, description="jira. https://<name>.atlassian.net")
    email: str | None = Field(None, max_length=254, description="jira. The account that made the token")
    default_project: str | None = Field(None, max_length=80, description="Jira project key or Linear team id")


class TrackerPatch(BaseModel):
    default_project: str | None = Field(None, max_length=80)
    sync: bool | None = Field(None, description="Keep the status the same on both sides")
    webhook_secret: str | None = Field(None, min_length=8, max_length=300, repr=False,
                                       description="linear. The signing secret of a webhook that a person added")


class TrackerOut(BaseModel):
    id: str
    kind: str
    name: str
    state: str
    state_detail: str
    default_project: str | None
    sync: bool
    webhook_url: str | None
    webhook_detail: str = Field(description="What a person still has to do. Empty = nothing")
    webhook_last_received_at: datetime | None
    created_at: datetime


class TrackerCreated(TrackerOut):
    webhook_secret: str | None = Field(None, description="jira. Shown only this once")


class TrackerProject(BaseModel):
    id: str
    name: str


class IssueIn(BaseModel):
    tracker_id: str
    project: str | None = Field(None, max_length=80, description="Absent = the tracker's default")
    key: str | None = Field(None, max_length=80, description="Link this existing issue instead of making one")


class IssueOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    finding_id: str
    integration_id: str
    key: str
    url: str
    remote_status: str
    remote_state: Literal["open", "done", "declined"]
    last_error: str
    synced_at: datetime | None
    created_at: datetime


def _tracker(ctx: Ctx, tracker_id: str) -> Integration:
    row = ctx.get(Integration, tracker_id)
    if row.kind not in service.KINDS:
        raise NotFound("Issue tracker not found")
    return row


def _out(ctx: Ctx, row: Integration) -> dict:
    hook = service.endpoint(ctx.db, row)
    return {k: getattr(row, k) for k in ("id", "kind", "name", "state", "state_detail", "created_at")} | {
        "default_project": row.config.get("default_project"), "sync": bool(row.config.get("sync")),
        "webhook_url": endpoint_url(hook) if hook else None, "webhook_detail": hook.detail if hook else "",
        "webhook_last_received_at": hook.last_received_at if hook else None}


def _finding(ctx: Ctx, finding_id: str, *, write: bool = False) -> Finding:
    f = ctx.get(Finding, finding_id)
    if write and f.classification == FindingClassification.SECURITY_VULNERABILITY:
        ctx.need("security:manage")
    return f


@router.get("/issue-trackers", response_model=PageOut[TrackerOut])
def list_trackers(page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    q = select(Integration).where(Integration.organization_id == ctx.org_id, Integration.kind.in_(service.KINDS))
    return paginate(ctx.db, q, Integration, page, lambda row: _out(ctx, row))


@router.post("/issue-trackers", response_model=TrackerCreated, status_code=201)
def connect_tracker(body: TrackerIn, ctx: Manager):
    row, _hook, secret = service.connect(ctx.db, ctx.org_id, kind=body.kind, token=body.token.strip(), site=body.site,
                                         email=(body.email or "").strip() or None, default_project=body.default_project)
    ctx.audit("integration.connected", "integration", row.id, kind=row.kind)
    ctx.db.flush()
    return _out(ctx, row) | {"webhook_secret": secret}


@router.patch("/issue-trackers/{tracker_id}", response_model=TrackerOut)
def update_tracker(tracker_id: str, body: TrackerPatch, ctx: Manager):
    row = _tracker(ctx, tracker_id)
    changes = body.model_dump(exclude_unset=True, exclude={"webhook_secret"})
    if changes.get("sync") is None:
        changes.pop("sync", None)
    row.config = row.config | changes
    if body.webhook_secret:
        service.set_webhook_secret(ctx.db, row, body.webhook_secret)
    ctx.audit("integration.updated", "integration", row.id, changed=sorted(body.model_fields_set))
    ctx.db.flush()
    return _out(ctx, row)


@router.delete("/issue-trackers/{tracker_id}", status_code=204)
def delete_tracker(tracker_id: str, ctx: Manager):
    """The issues stay in the tracker. Their links to findings are removed."""
    row = _tracker(ctx, tracker_id)
    ctx.audit("integration.deleted", "integration", row.id, kind=row.kind)
    service.disconnect(ctx.db, row)


@router.get("/issue-trackers/{tracker_id}/projects", response_model=PageOut[TrackerProject])
def list_tracker_projects(tracker_id: str, ctx: Writer):
    return {"items": service.client(_tracker(ctx, tracker_id)).projects()}


@router.get("/findings/{finding_id}/issues", response_model=PageOut[IssueOut])
def list_issues(finding_id: str, page: Page, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    f = _finding(ctx, finding_id)
    return paginate(ctx.db, select(IssueLink).where(IssueLink.finding_id == f.id), IssueLink, page, IssueOut.model_validate)


@router.post("/findings/{finding_id}/issues", response_model=IssueOut, status_code=201)
def create_issue(finding_id: str, body: IssueIn, ctx: Writer):
    """One issue per finding and tracker. Asking again returns the same one."""
    f, row = _finding(ctx, finding_id, write=True), _tracker(ctx, body.tracker_id)
    link = service.attach(ctx.db, f, row, body.key) if body.key else service.create(ctx.db, f, row, body.project)
    ctx.audit("finding.issue_linked", "finding", f.id, tracker=row.kind, issue=link.key)
    return link


@router.post("/issues/{link_id}/sync", response_model=IssueOut)
def sync_issue(link_id: str, ctx: Writer):
    """Compares both sides now, also after repeated failures."""
    link = ctx.get(IssueLink, link_id)
    _finding(ctx, link.finding_id, write=True)
    link.sync_attempts = 0
    ctx.db.flush()
    service.sync_link(ctx.db, link.id)
    ctx.audit("finding.issue_synced", "finding", link.finding_id, issue=link.key)
    ctx.db.flush()
    return link


@router.delete("/issues/{link_id}", status_code=204)
def unlink_issue(link_id: str, ctx: Writer):
    """Removes the link only. The issue stays in the tracker."""
    link = ctx.get(IssueLink, link_id)
    _finding(ctx, link.finding_id, write=True)
    ctx.audit("finding.issue_unlinked", "finding", link.finding_id, issue=link.key)
    ctx.db.delete(link)
