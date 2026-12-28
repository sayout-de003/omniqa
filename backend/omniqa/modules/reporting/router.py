import json
from datetime import datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from omniqa_contracts.enums import TERMINAL_RUN, Severity, TestCategory
from pydantic import AwareDatetime, BaseModel, ConfigDict
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Invalid
from ...core.pagination import Page, paginate
from ...db import models as m
from . import kinds, render, service

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("reports:read"))]
FORMATS = {"html": ("text/html; charset=utf-8", "html"), "csv": ("text/csv; charset=utf-8", "csv"),
           "junit": ("application/xml", "xml"), "sarif": ("application/sarif+json", "sarif"),
           "json": ("application/json", "json"), "pdf": ("application/pdf", "pdf")}
MAX_PERIOD = timedelta(days=366)
ReportKind = Literal["features", "execution", "defects", "security", "performance", "visual", "accessibility", "release", "repairs"]


def _response(body: str | bytes, format: str, name: str, download: bool) -> Response:
    mime, extension = FORMATS[format]
    return Response(body, media_type=mime, headers={
        "Content-Disposition": f'{"attachment" if download else "inline"}; filename="omniqa-{name}.{extension}"',
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox", "Cache-Control": "no-store"})


def _period(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    end = end or m.now()
    start = start or end - timedelta(days=90)
    if start >= end:
        raise Invalid("The start of the period must be before its end.")
    if end - start > MAX_PERIOD:
        raise Invalid("Choose a period of at most one year.")
    return start, end


def _render(document: dict[str, Any], format: str, name: str, download: bool) -> Response:
    if format == "json":
        body: str | bytes = json.dumps(document, default=lambda v: v.isoformat())
    else:
        body = {"html": render.to_html, "csv": render.to_csv, "pdf": render.to_pdf}[format](document)
    return _response(body, format, name, download)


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
def run_report(run_id: str, ctx: Reader, format: Literal["json", "html", "csv", "junit", "sarif", "pdf"] = "json",
               download: bool = False) -> Response:
    """The report stored when the run ended, or the state so far while it is still running."""
    run = ctx.get(m.TestRun, run_id)
    stored = ctx.db.scalar(select(m.Report).where(m.Report.run_id == run.id, m.Report.kind == "run").order_by(
        m.Report.id.desc())) if run.status in TERMINAL_RUN else None
    data = stored.data if stored else json.loads(json.dumps(service.build_report(ctx.db, run), default=str))
    body = {"json": json.dumps, "html": service.to_html, "csv": service.to_csv, "junit": service.to_junit,
            "sarif": lambda r: json.dumps(service.to_sarif(r)),
            "pdf": lambda r: render.to_pdf(render.run_document(r))}[format](data)
    return _response(body, format, run.id, download)


@router.get("/projects/{project_id}/reports/{kind}", response_class=Response)
def project_report(
    project_id: str, kind: ReportKind, ctx: Reader, format: Literal["json", "html", "csv", "pdf"] = "json",
    download: bool = False, from_: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    to: AwareDatetime | None = None, environment_id: str | None = None, branch: str | None = None,
    commit_sha: str | None = None, application_version: str | None = None, category: TestCategory | None = None,
    severity: Severity | None = None,
) -> Response:
    """Default period: the last 90 days. JSON: {schema_version, kind, title, scope, generated_at, period, sections:
    [{key, title, basis, note, figures: [{key, label, value, unit, basis, note}], columns: [{key, label}], rows, total,
    truncated}], limits}. `basis` is measured or inferred."""
    project = ctx.get(m.Project, project_id)
    if environment_id:
        ctx.get(m.Environment, environment_id)
    start, end = _period(from_, to)
    scope = kinds.Scope(project, start, end, environment_id, branch, commit_sha, application_version, category, severity)
    return _render(kinds.project_report(ctx.db, kind, scope), format, f"{kind}-{project.id}", download)


@router.get("/organizations/{organization_id}/reports/quality", response_class=Response)
def quality_report(
    organization_id: str, ctx: Reader, format: Literal["json", "html", "csv", "pdf"] = "json", download: bool = False,
    from_: Annotated[AwareDatetime | None, Query(alias="from")] = None, to: AwareDatetime | None = None,
    workspace_id: str | None = None,
) -> Response:
    """All projects side by side. Same form as a project report."""
    if workspace_id:
        ctx.get(m.Workspace, workspace_id)
    start, end = _period(from_, to)
    document = kinds.quality_report(ctx.db, ctx.db.get_one(m.Organization, organization_id), start, end, workspace_id)
    return _render(document, format, f"quality-{organization_id}", download)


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
