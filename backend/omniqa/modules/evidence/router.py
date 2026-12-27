import re
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.pagination import Page, paginate
from ...db import models as m
from . import service

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("reports:read"))]
INLINE = {"image/png", "image/jpeg", "image/webp", "video/webm", "application/json", "text/plain"}


class EvidenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    run_id: str | None
    scenario_execution_id: str | None
    type: str
    label: str
    sha256: str
    mime_type: str
    size: int
    data: dict[str, Any]
    application_version: str | None
    environment_id: str | None
    redaction_status: str
    derived_from_id: str | None
    created_at: datetime
    expires_at: datetime | None


class EvidencePage(BaseModel):
    items: list[EvidenceOut]
    next_cursor: str | None


class Region(BaseModel):
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)


class RedactIn(BaseModel):
    texts: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field([], max_length=50)
    regions: list[Region] = Field([], max_length=50)


@router.get("/test-runs/{run_id}/evidence")
def list_evidence(run_id: str, ctx: Reader, page: Page, type: str | None = None,
                  scenario_execution_id: str | None = None) -> EvidencePage:
    ctx.get(m.TestRun, run_id)
    stmt = select(m.EvidenceAsset).where(m.EvidenceAsset.organization_id == ctx.org_id, m.EvidenceAsset.run_id == run_id)
    if type:
        stmt = stmt.where(m.EvidenceAsset.type == type)
    if scenario_execution_id:
        stmt = stmt.where(m.EvidenceAsset.scenario_execution_id == scenario_execution_id)
    return paginate(ctx.db, stmt, m.EvidenceAsset, page, EvidenceOut.model_validate)


@router.get("/evidence/{evidence_id}")
def get_evidence(evidence_id: str, ctx: Reader) -> EvidenceOut:
    return EvidenceOut.model_validate(ctx.get(m.EvidenceAsset, evidence_id))


@router.get("/evidence/{evidence_id}/content")
def get_content(evidence_id: str, ctx: Reader) -> Response:
    row = ctx.get(m.EvidenceAsset, evidence_id)
    data = service.read_bytes(ctx.db, row.id)
    # Captured pages are hostile content. Only inert types are shown inline, everything else is a download.
    inline = row.mime_type in INLINE
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", row.label or row.type).strip("-.")[:80] or row.id
    return Response(data, media_type=row.mime_type if inline else "application/octet-stream", headers={
        "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"',
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, max-age=3600, immutable", "ETag": f'"{row.sha256}"',
    })


@router.post("/evidence/{evidence_id}/redact", status_code=201)
def redact(evidence_id: str, body: RedactIn, ctx: Annotated[Ctx, Depends(require("findings:write"))]) -> EvidenceOut:
    row = ctx.get(m.EvidenceAsset, evidence_id)
    new = service.redact(ctx.db, row, texts=body.texts, regions=[(r.x, r.y, r.width, r.height) for r in body.regions])
    ctx.audit("evidence.redacted", "evidence", row.id, derived_id=new.id)
    return EvidenceOut.model_validate(new)
