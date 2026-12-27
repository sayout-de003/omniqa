from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.errors import Conflict, Invalid, Unavailable
from ...core.tenancy import system_session, tenant_session
from ...db.models import Invoice, Organization, Subscription, now
from ..usage.plans import OVERAGE, PLANS
from ..usage.service import _COUNTED, allowances, lock, month_start, overage_paise, subscription, used_since


def change_plan(db: Session, org_id: str, key: str) -> Subscription:
    lock(db, org_id, "billing")
    sub = subscription(db, org_id)
    new, old = PLANS[key], PLANS[sub.plan]
    if key == sub.plan:
        return sub
    if new.price_paise is None:
        raise Unavailable("Enterprise plans are set up by contract. Contact sales.", code="contact_sales")
    if new.price_paise > (old.price_paise or 0) and get_settings().env == "production":
        # Upgrading without a way to pay would give paid plans away.
        raise Unavailable("Upgrades are not available: no payment provider is configured.", code="payments_unavailable")
    over = {}
    for what, (model, active, label) in _COUNTED.items():
        limit = sub.limits_override.get(what, getattr(new, what))
        q = select(func.count()).select_from(model).where(model.organization_id == org_id)
        used = db.scalar(q.where(active) if active is not None else q)
        if limit is not None and used > limit:
            over[label] = {"used": used, "limit": limit}
    if over:
        raise Conflict(f"The {new.name} plan is too small for what you use now.", code="plan_too_small", details=over)
    sub.plan = key
    if sub.spending_cap_inr is not None and sub.spending_cap_inr * 100 < new.price_paise or key == "free":
        sub.spending_cap_inr = None  # back to the safe default: stop at the allowance
    return sub


def set_spending_cap(db: Session, org_id: str, cap_inr: int | None) -> Subscription:
    lock(db, org_id, "billing")
    sub = subscription(db, org_id)
    price = PLANS[sub.plan].price_paise
    if cap_inr is not None:
        if sub.plan == "free":
            raise Invalid("The Free plan has no paid usage. Choose a paid plan first.")
        if price is not None and cap_inr * 100 < price:
            raise Invalid(f"The cap must be at least the plan's price, {price // 100} INR.")
    sub.spending_cap_inr = cap_inr
    return sub


def generate_invoice(db: Session, org_id: str, start: datetime, end: datetime) -> Invoice:
    """One invoice per organisation and period; repeating the call returns the first one."""
    lock(db, org_id, "billing")
    found = db.scalar(select(Invoice).where(Invoice.organization_id == org_id, Invoice.period_start == start))
    if found:
        return found
    sub = subscription(db, org_id)
    plan = PLANS[sub.plan]
    lines = [{"kind": "plan", "description": f"{plan.name} plan", "amount_paise": plan.price_paise or 0}]
    # Plans without paid usage stop at the allowance. A small overshoot by the last job is not charged.
    if sub.spending_cap_inr is not None:
        room = max(0, sub.spending_cap_inr * 100 - (plan.price_paise or 0))
        used, allowed = used_since(db, org_id, start, end), allowances(sub)
        for meter, cost in overage_paise(used, allowed).items():
            amount = min(round(cost), room)
            room -= amount
            if amount:
                unit, rate = OVERAGE[meter]
                lines.append({"kind": "overage", "meter": meter, "quantity": used[meter] - allowed[meter],
                              "unit": unit, "rate_paise": rate, "amount_paise": amount,
                              "description": f"Extra {meter.replace('_', ' ')}"})
    invoice = Invoice(organization_id=org_id, period_start=start, period_end=end, lines=lines,
                      amount_paise=sum(x["amount_paise"] for x in lines), status="draft")
    db.add(invoice)
    db.flush()
    return invoice


def previous_month(at: datetime | None = None) -> tuple[datetime, datetime]:
    end = month_start(at)
    return month_start(end - timedelta(days=1)), end


def generate_all_invoices() -> int:
    """For a monthly schedule: invoices every organisation on a paid plan for the month that just ended."""
    start, end = previous_month(now())
    with system_session() as db:
        ids = db.scalars(select(Subscription.organization_id).join(
            Organization, Organization.id == Subscription.organization_id).where(
            Subscription.plan != "free", Organization.created_at < end, Organization.deleted_at.is_(None))).all()
    for org_id in ids:
        with tenant_session(org_id) as db:
            generate_invoice(db, org_id, start, end)
    return len(ids)
