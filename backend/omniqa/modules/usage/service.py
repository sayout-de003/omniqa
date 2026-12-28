"""Metering and limits. Periods are calendar months in UTC."""

from datetime import UTC, datetime

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ...core.errors import LimitExceeded
from ...core.ids import new_id
from ...db.models import Membership, Project, Subscription, TestRun, UsageEvent, WorkerAgent, now
from .plans import METERS, OVERAGE, PLANS, Plan

# A run cannot do useful work without these. The LLM is optional, so its meters do not stop a run.
RUN_METERS = ("browser_seconds", "api_requests", "analysis_seconds", "evidence_bytes")
_ACTIVE_EXCLUDES = ("completed", "partial", "failed", "cancelled")
_COUNTED = {
    "projects": (Project, Project.archived_at.is_(None), "projects"),
    "members": (Membership, None, "members"),
    "local_agents": (WorkerAgent, WorkerAgent.revoked_at.is_(None), "local agents"),
}


def month_start(at: datetime | None = None) -> datetime:
    return (at or now()).astimezone(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def subscription(db: Session, org_id: str) -> Subscription:
    return db.scalars(select(Subscription).where(Subscription.organization_id == org_id)).one()


def plan_of(db: Session, org_id: str) -> Plan:
    return PLANS[subscription(db, org_id).plan]


def require_feature(db: Session, org_id: str, feature: str) -> None:
    plan = plan_of(db, org_id)
    if feature not in plan.features:
        raise LimitExceeded(f"The {plan.name} plan does not include this.", code="plan_feature",
                            details={"feature": feature, "plan": plan.key})


def check_count_limit(db: Session, org_id: str, what: str, *, extra: int = 0) -> None:
    """Call before adding one more. Serialises creation per organisation, so the limit holds under concurrency."""
    lock(db, org_id, what)
    sub = subscription(db, org_id)
    limit = sub.limits_override.get(what, getattr(PLANS[sub.plan], what))
    model, active, label = _COUNTED[what]
    q = select(func.count()).select_from(model).where(model.organization_id == org_id)
    used = db.scalar(q.where(active) if active is not None else q) + extra
    if limit is not None and used >= limit:
        raise LimitExceeded(f"Your plan allows {limit} {label}. Upgrade to add more.", code="plan_limit",
                            details={"limit": limit, "used": used})


def lock(db: Session, org_id: str, name: str) -> None:
    db.execute(text("select pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"{org_id}:{name}"})


def used_since(db: Session, org_id: str, start: datetime, end: datetime | None = None,
               project_id: str | None = None) -> dict[str, float]:
    q = select(UsageEvent.meter, func.sum(UsageEvent.quantity)).where(
        UsageEvent.organization_id == org_id, UsageEvent.created_at >= start)
    if end:
        q = q.where(UsageEvent.created_at < end)
    if project_id:
        q = q.where(UsageEvent.project_id == project_id)
    return dict.fromkeys(METERS, 0.0) | {m: float(n) for m, n in db.execute(q.group_by(UsageEvent.meter))}


def allowances(sub: Subscription) -> dict[str, float | None]:
    base = PLANS[sub.plan].monthly
    return {m: sub.limits_override.get(m, base[m]) for m in METERS}


def overage_paise(used: dict[str, float], allowed: dict[str, float | None]) -> dict[str, float]:
    out = {}
    for m, (unit, rate) in OVERAGE.items():
        limit = allowed[m]
        if limit is not None and used[m] > limit:
            out[m] = (used[m] - limit) / unit * rate
    return out


def organization_remaining(db: Session, org_id: str) -> dict[str, float | None]:
    """What is left of the allowance, plus what the spending cap still pays for. Without a cap there is no overage."""
    sub = subscription(db, org_id)
    used, allowed = used_since(db, org_id, month_start()), allowances(sub)
    money = 0.0
    if sub.spending_cap_inr is not None:
        price = PLANS[sub.plan].price_paise or 0
        money = max(0.0, sub.spending_cap_inr * 100 - price - sum(overage_paise(used, allowed).values()))
    out: dict[str, float | None] = {}
    for m in METERS:
        unit, rate = OVERAGE[m]
        out[m] = None if allowed[m] is None else max(0.0, allowed[m] - used[m]) + money / rate * unit
    return out


def remaining_budget(db: Session, *, organization_id: str, project_id: str) -> dict[str, float | None]:
    """The smaller of the organisation's and the project's remaining amount, per meter. None = no limit."""
    left = organization_remaining(db, organization_id)
    budgets = db.scalar(select(Project.budgets).where(
        Project.id == project_id, Project.organization_id == organization_id)) or {}
    limits = {m: budgets.get(f"monthly_{m}") for m in METERS}
    if any(v is not None for v in limits.values()):
        used = used_since(db, organization_id, month_start(), project_id=project_id)
        for m, limit in limits.items():
            if limit is not None:
                own = max(0.0, limit - used[m])
                left[m] = own if left[m] is None else min(own, left[m])
    return left


def check_run_allowed(db: Session, *, organization_id: str, project_id: str, kind: str | None = None) -> None:
    """Call in the transaction that inserts the run: the lock then makes the concurrency limit exact. With `kind`, a run
    is also refused when a typical one of that kind would not fit into what is left."""
    lock(db, organization_id, "runs")
    sub = subscription(db, organization_id)
    if sub.status not in ("active", "past_due"):  # past_due is the grace period
        raise LimitExceeded("An invoice is unpaid, so new runs are stopped. Pay it to continue.", code="subscription_inactive")
    limit = sub.limits_override.get("concurrent_runs", PLANS[sub.plan].concurrent_runs)
    active = db.scalar(select(func.count()).select_from(TestRun).where(
        TestRun.organization_id == organization_id, TestRun.status.not_in(_ACTIVE_EXCLUDES),
        # A run that waits for an approval uses nothing. Otherwise strangers' pull requests could block all others.
        ~((TestRun.status == "queued") & TestRun.approved_by.is_(None)
          & (func.coalesce(TestRun.config["approval_reasons"].astext, "[]") != "[]"))))
    if limit is not None and active >= limit:
        raise LimitExceeded(f"Your plan allows {limit} runs at the same time. Wait for one to finish.",
                            code="concurrent_runs", details={"limit": limit, "active": active})
    left = remaining_budget(db, organization_id=organization_id, project_id=project_id)
    empty = [m for m in RUN_METERS if left[m] is not None and left[m] <= 0]
    if empty:
        raise LimitExceeded("This month's budget is used up. Raise the limit or wait for the next month.",
                            code="budget_exhausted", details={"meters": empty})
    if kind:
        from .estimate import estimate

        expected = estimate(db, organization_id=organization_id, project_id=project_id, kind=kind)
        if expected.exceeded:
            raise LimitExceeded("A run like the last ones needs more than what is left of this month's budget. Raise the limit "
                                "or start a smaller run.", code="estimate_exceeds_budget",
                                details={"meters": [x.model_dump() for x in expected.meters if x.meter in expected.exceeded]})


def record_usage(db: Session, *, organization_id: str, project_id: str | None, run_id: str | None, meter: str,
                 quantity: float, idempotency_key: str) -> None:
    if meter not in METERS:
        raise ValueError(f"unknown meter {meter}")
    if quantity < 0:
        raise ValueError("usage cannot be negative")
    if quantity == 0:
        return
    inserted = db.scalar(insert(UsageEvent).values(
        id=new_id("use"), organization_id=organization_id, project_id=project_id, run_id=run_id, meter=meter,
        quantity=quantity, idempotency_key=f"{organization_id}:{idempotency_key}", created_at=now(), updated_at=now(),
    ).on_conflict_do_nothing(index_elements=["idempotency_key"]).returning(UsageEvent.id))
    if inserted:
        _alert_on_threshold(db, organization_id, meter, quantity)


def _alert_on_threshold(db: Session, org_id: str, meter: str, added: float) -> None:
    allowed = allowances(subscription(db, org_id))[meter]
    if not allowed:
        return
    after = used_since(db, org_id, month_start())[meter]
    crossed = [p for p in (80, 100) if after - added < allowed * p / 100 <= after]
    if crossed:
        from ..notifications.service import notify

        label = meter.replace("_", " ")
        notify(db, organization_id=org_id, event="usage.threshold", title=f"{crossed[-1]}% of {label} used",
               body=f"This month's allowance of {label} is {crossed[-1]}% used.", url="/settings/usage",
               data={"meter": meter, "used": after, "allowance": allowed, "percent": crossed[-1]})
