import json
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Response
from omniqa_contracts.enums import TERMINAL_RUN
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.pagination import Page, paginate
from ...db import models as m
from . import service

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("reports:read"))]
FORMATS = {"html": ("text/html; charset=utf-8", "html"), "csv": ("text/csv; charset=utf-8", "csv"),
           "junit": ("application/xml", "xml"), "sarif": ("application/sarif+json", "sarif"),
           "json": ("application/json", "json")}


class ReportOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    run_id: str | None
    kind: str
    created_at: datetime


class ReportPage(BaseModel):
    items: list[ReportOut]
    next_cursor: str | None


class TrendPoint(BaseModel):
    run_id: str
    finished_at: datetime
    status: str
    branch: str | None
    commit_sha: str | None
    executions: dict[str, Any]
    findings: dict[str, Any]
    coverage: dict[str, Any]
    gate_passed: bool | None


@router.get("/projects/{project_id}/reports")
def list_reports(project_id: str, ctx: Reader, page: Page) -> ReportPage:
    ctx.get(m.Project, project_id)
    return paginate(ctx.db, select(m.Report).where(m.Report.organization_id == ctx.org_id, m.Report.project_id == project_id),
                    m.Report, page, ReportOut.model_validate)


@router.get("/test-runs/{run_id}/report", response_class=Response)
def run_report(run_id: str, ctx: Reader, format: Literal["json", "html", "csv", "junit", "sarif"] = "json",
               download: bool = False) -> Response:
    """The report stored when the run ended, or the state so far while it is still running."""
    run = ctx.get(m.TestRun, run_id)
    stored = ctx.db.scalar(select(m.Report).where(m.Report.run_id == run.id, m.Report.kind == "run").order_by(
        m.Report.id.desc())) if run.status in TERMINAL_RUN else None
    data = stored.data if stored else json.loads(json.dumps(service.build_report(ctx.db, run), default=str))
    body = {"json": json.dumps, "html": service.to_html, "csv": service.to_csv, "junit": service.to_junit,
            "sarif": lambda r: json.dumps(service.to_sarif(r))}[format](data)
    mime, extension = FORMATS[format]
    return Response(body, media_type=mime, headers={
        "Content-Disposition": f'{"attachment" if download else "inline"}; filename="omniqa-{run.id}.{extension}"',
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox", "Cache-Control": "no-store"})


@router.get("/projects/{project_id}/trends")
def trends(project_id: str, ctx: Reader, environment_id: str | None = None, branch: str | None = None) -> list[TrendPoint]:
    """The last 50 finished runs, oldest first."""
    ctx.get(m.Project, project_id)
    R = m.TestRun
    stmt = select(R).where(R.organization_id == ctx.org_id, R.project_id == project_id, R.kind != "discovery",
                           R.status.in_(["completed", "partial"]), R.finished_at.is_not(None))
    if environment_id:
        stmt = stmt.where(R.environment_id == environment_id)
    if branch:
        stmt = stmt.where(R.branch == branch)
    rows = list(ctx.db.scalars(stmt.order_by(R.finished_at.desc()).limit(50)))
    return [TrendPoint(run_id=r.id, finished_at=r.finished_at, status=r.status, branch=r.branch, commit_sha=r.commit_sha,
                       executions=r.summary.get("executions", {}), findings=r.summary.get("findings", {}),
                       coverage=r.summary.get("coverage", {}), gate_passed=r.gate.get("passed")) for r in reversed(rows)]
