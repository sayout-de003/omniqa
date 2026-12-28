from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ...core.context import Ctx, require
from ...db.models import Project, UsageEvent
from . import service
from .estimate import Estimate, estimate
from .plans import METERS, PLANS

router = APIRouter(prefix="/usage")


class MeterOut(BaseModel):
    meter: str
    used: float
    limit: float | None = Field(description="Monthly allowance. null = no limit")
    remaining: float | None = None


class UsageOut(BaseModel):
    period_start: datetime
    period_end: datetime
    plan: str
    meters: list[MeterOut]
    overage_inr: float
    spending_cap_inr: int | None
    counts: dict[str, int]
    count_limits: dict[str, int | None]


class DailyOut(BaseModel):
    day: date
    quantity: float


@router.get("", response_model=UsageOut)
def current_usage(ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    sub = service.subscription(ctx.db, ctx.org_id)
    start = service.month_start()
    used, allowed = service.used_since(ctx.db, ctx.org_id, start), service.allowances(sub)
    left = service.organization_remaining(ctx.db, ctx.org_id)
    counts = {}
    for what, (model, active, _) in service._COUNTED.items():
        q = select(func.count()).select_from(model).where(model.organization_id == ctx.org_id)
        counts[what] = ctx.db.scalar(q.where(active) if active is not None else q)
    return UsageOut(
        period_start=start, period_end=service.month_start(start + timedelta(days=32)), plan=sub.plan, spending_cap_inr=sub.spending_cap_inr,
        meters=[MeterOut(meter=m, used=used[m], limit=allowed[m], remaining=left[m]) for m in METERS],
        overage_inr=round(sum(service.overage_paise(used, allowed).values()) / 100, 2), counts=counts,
        count_limits={w: sub.limits_override.get(w, getattr(PLANS[sub.plan], w)) for w in counts})


@router.get("/projects/{project_id}", response_model=list[MeterOut])
def project_usage(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]):
    project = ctx.get(Project, project_id)
    used = service.used_since(ctx.db, ctx.org_id, service.month_start(), project_id=project.id)
    left = service.remaining_budget(ctx.db, organization_id=ctx.org_id, project_id=project.id)
    return [MeterOut(meter=m, used=used[m], limit=project.budgets.get(f"monthly_{m}"), remaining=left[m])
            for m in METERS]


@router.get("/projects/{project_id}/estimate", response_model=Estimate)
def estimate_run(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                 kind: Literal["full", "discovery", "regression", "targeted", "checks"] = "full"):
    """Show it before a person starts a run. Starting a run applies the same check."""
    project = ctx.get(Project, project_id)
    return estimate(ctx.db, organization_id=ctx.org_id, project_id=project.id, kind=kind)


@router.get("/daily", response_model=list[DailyOut])
def daily_usage(meter: Literal[METERS], ctx: Annotated[Ctx, Depends(require("billing:read"))],
                project_id: str | None = None, months: Annotated[int, Query(ge=1, le=12)] = 1):
    day = func.date(func.timezone("UTC", UsageEvent.created_at))
    start = service.month_start()
    for _ in range(months - 1):
        start = service.month_start(start - timedelta(days=1))
    q = select(day, func.sum(UsageEvent.quantity)).where(
        UsageEvent.organization_id == ctx.org_id, UsageEvent.meter == meter, UsageEvent.created_at >= start)
    if project_id:
        q = q.where(UsageEvent.project_id == project_id)
    return [DailyOut(day=d, quantity=n) for d, n in ctx.db.execute(q.group_by(day).order_by(day))]
