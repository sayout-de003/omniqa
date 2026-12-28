"""What a run will probably use, before it starts.

`past_runs`: the middle value and the maximum of the project's last runs of the same kind. Good enough to refuse a run that
would stop halfway. `budget`: with fewer than three such runs there is no experience to go by, so this is the most that the
time limits allow. It is far above normal use, so it informs and never refuses.
"""

from statistics import median
from typing import Any, Literal

from omniqa_contracts.enums import RunStatus
from omniqa_contracts.protocol import Budget
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db.models import Project, Repository, Scenario, TestRun, UsageEvent
from . import service
from .plans import METERS

PAST_RUNS, ENOUGH = 10, 3


class MeterEstimate(BaseModel):
    meter: str
    typical: float | None = Field(description="null when the estimate comes from the time limits")
    high: float
    remaining: float | None = Field(description="Left this month for this project. null = no limit")


class Estimate(BaseModel):
    basis: Literal["past_runs", "budget"]
    runs: int = Field(description="How many past runs it is based on")
    explanation: str
    meters: list[MeterEstimate]
    typical_cost_inr: float | None = Field(description="Cost beyond the plan's allowance. 0 = included in the plan")
    high_cost_inr: float
    exceeded: list[str] = Field(description="Meters without enough left for a typical run. Such a run is refused")


def estimate(db: Session, *, organization_id: str, project_id: str, kind: str, config: dict[str, Any] | None = None) -> Estimate:
    left = service.remaining_budget(db, organization_id=organization_id, project_id=project_id)
    runs = db.scalars(select(TestRun.id).where(
        TestRun.organization_id == organization_id, TestRun.project_id == project_id, TestRun.kind == kind,
        TestRun.status.in_((RunStatus.COMPLETED, RunStatus.PARTIAL))).order_by(TestRun.id.desc()).limit(PAST_RUNS)).all()
    if len(runs) >= ENOUGH:
        per_run = {r: dict.fromkeys(METERS, 0.0) for r in runs}
        for run_id, meter, n in db.execute(select(UsageEvent.run_id, UsageEvent.meter, func.sum(UsageEvent.quantity)).where(
                UsageEvent.organization_id == organization_id, UsageEvent.run_id.in_(runs))
                .group_by(UsageEvent.run_id, UsageEvent.meter)):
            if meter in METERS:
                per_run[run_id][meter] = float(n)
        typical = {m: median(u[m] for u in per_run.values()) for m in METERS}
        high = {m: max(u[m] for u in per_run.values()) for m in METERS}
        text = f"From the last {len(runs)} runs of this kind in this project."
    else:
        typical, high = None, _by_time_limits(db, organization_id, project_id, kind, config or {})
        text = "There are not enough finished runs of this kind yet. This is the most that the time limits allow, not a forecast."
    sub = service.subscription(db, organization_id)
    used, allowed = service.used_since(db, organization_id, service.month_start()), service.allowances(sub)

    def cost(extra: dict[str, float]) -> float:
        after = {m: used[m] + extra.get(m, 0.0) for m in METERS}
        more = sum(service.overage_paise(after, allowed).values()) - sum(service.overage_paise(used, allowed).values())
        return round(more / 100, 2) if sub.spending_cap_inr is not None else 0.0  # without a cap there is no paid usage

    return Estimate(
        basis="past_runs" if typical else "budget", runs=len(runs) if typical else 0, explanation=text,
        meters=[MeterEstimate(meter=m, typical=typical[m] if typical else None, high=high[m], remaining=left[m])
                for m in METERS if high.get(m)],
        typical_cost_inr=cost(typical) if typical else None, high_cost_inr=cost(high),
        exceeded=[m for m in service.RUN_METERS if typical and left[m] is not None and typical[m] > left[m]])


def _by_time_limits(db: Session, org_id: str, project_id: str, kind: str, config: dict[str, Any]) -> dict[str, float]:
    project = db.scalar(select(Project).where(Project.id == project_id, Project.organization_id == org_id))
    limits = {**project.budgets, **config.get("budget", {})}
    seconds = Budget.model_validate({k: v for k, v in limits.items() if k in Budget.model_fields and v is not None}).timeout_seconds
    scenarios = db.scalar(select(func.count()).select_from(Scenario).where(
        Scenario.organization_id == org_id, Scenario.project_id == project_id, Scenario.state == "approved",
        Scenario.adapter == "browser"))
    if ids := config.get("scenario_ids"):
        scenarios = len(ids)
    repository = db.scalar(select(Repository.id).where(Repository.organization_id == org_id, Repository.project_id == project_id).limit(1))
    jobs = {"discovery": 1, "full": 1 + scenarios}.get(kind, scenarios)
    return {"browser_seconds": float(seconds * jobs),
            "analysis_seconds": float(seconds) if repository and kind not in ("verify", "checks") else 0.0}
