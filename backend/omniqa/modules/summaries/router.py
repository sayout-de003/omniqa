from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from ...core.context import Ctx, require
from . import service

router = APIRouter()


class ProjectWeek(BaseModel):
    id: str
    name: str
    runs: int
    runs_by_status: dict[str, int]
    gate_passed: int
    gate_failed: int
    tests_passed: int
    tests_evaluated: int
    pass_percent: float | None = Field(description="None = no test had a result")
    previous_pass_percent: float | None
    scenarios_newly_failing: int
    new_findings: int
    verified_fixed: int
    open_findings: dict[str, int] = Field(description="By severity, as of now")
    repairs_merged: int
    assessed: bool = Field(description="A run of this week has a quality assessment")
    quality_index: float | None = Field(description="Of the last one. None = not assessed, or too little was tested")
    previous_quality_index: float | None
    quality_coverage: float | None = Field(description="0 to 1")
    ready: bool | None = Field(description="None = not known, which is not ready")


class WeekSummary(BaseModel):
    week: str
    start: str = Field(alias="from")
    to: str
    projects: list[ProjectWeek]


@router.get("/quality-summary/weekly", response_model=WeekSummary)
def weekly(ctx: Annotated[Ctx, Depends(require("reports:read"))],
           day: Annotated[date | None, Query(description="Any day of the week. Absent = last week")] = None):
    start = service.week_start(datetime(day.year, day.month, day.day, tzinfo=UTC) if day else None)
    return service.build(ctx.db, ctx.org_id, start if day else start - timedelta(days=7))
