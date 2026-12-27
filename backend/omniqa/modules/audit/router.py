import csv
import io
import json
from collections.abc import Iterator
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Select, select

from ...core.context import Ctx, require
from ...core.pagination import Page, PageOut, paginate
from ...core.tenancy import tenant_session
from ...db.models import AuditEvent

router = APIRouter(prefix="/organizations/{organization_id}/audit-events")
COLUMNS = ("created_at", "actor_type", "actor_id", "action", "target_type", "target_id", "ip", "request_id", "data")


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    created_at: datetime
    actor_type: str
    actor_id: str
    action: str
    target_type: str
    target_id: str
    data: dict[str, Any]
    ip: str
    request_id: str


class Filters:
    def __init__(self, action: Annotated[str | None, Query(description="Exact, or a prefix such as member.")] = None,
                 actor_id: str | None = None, target_id: str | None = None, since: datetime | None = None,
                 until: datetime | None = None):
        self.where = []
        if action:
            self.where.append(AuditEvent.action.startswith(action, autoescape=True))
        if actor_id:
            self.where.append(AuditEvent.actor_id == actor_id)
        if target_id:
            self.where.append(AuditEvent.target_id == target_id)
        if since:
            self.where.append(AuditEvent.created_at >= since)
        if until:
            self.where.append(AuditEvent.created_at < until)

    def query(self, org_id: str) -> Select:
        return select(AuditEvent).where(AuditEvent.organization_id == org_id, *self.where)


@router.get("", response_model=PageOut[AuditOut])
def list_events(organization_id: str, page: Page, filters: Annotated[Filters, Depends()],
                ctx: Annotated[Ctx, Depends(require("audit:read"))]):
    return paginate(ctx.db, filters.query(ctx.org_id), AuditEvent, page, AuditOut.model_validate)


def _cell(value: Any) -> str:
    text = value.isoformat() if isinstance(value, datetime) else (
        json.dumps(value, default=str) if isinstance(value, dict) else str(value))
    # Spreadsheets run cells that start with these characters as formulas.
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _csv(org_id: str, query: Select) -> Iterator[str]:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(COLUMNS)
    with tenant_session(org_id) as db:  # outlives the request's session
        for e in db.scalars(query.order_by(AuditEvent.id).execution_options(yield_per=500)):
            writer.writerow([_cell(getattr(e, c)) for c in COLUMNS])
            yield buffer.getvalue()
            buffer.seek(0)
            buffer.truncate()
    yield buffer.getvalue()


@router.get("/export")
def export_events(organization_id: str, filters: Annotated[Filters, Depends()], ctx: Annotated[Ctx, Depends(require("audit:read"))]):
    ctx.audit("audit.exported", "organization", ctx.org_id)
    return StreamingResponse(_csv(ctx.org_id, filters.query(ctx.org_id)), media_type="text/csv",
                             headers={"Content-Disposition": 'attachment; filename="audit-events.csv"'})
