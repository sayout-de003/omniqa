from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.errors import Conflict, Invalid, LimitExceeded, Unavailable
from ...core.tenancy import system_session, tenant_session
from ...db.models import AuditEvent, Invoice, Organization, Subscription, now
from ..notifications.service import notify
from ..usage.plans import OVERAGE, PLANS
from ..usage.service import _COUNTED, allowances, lock, month_start, overage_paise, subscription, used_since
from . import providers

PAY_WITHIN = timedelta(days=7)
SMALLEST_PAISE = 5000  # Providers refuse very small charges. Below this an invoice is waived.


def change_plan(db: Session, org_id: str, key: str) -> Subscription:
    lock(db, org_id, "billing")
    sub = subscription(db, org_id)
    new, old = PLANS[key], PLANS[sub.plan]
    if key == sub.plan:
        sub.next_plan = sub.change_at = None
        return sub
    if new.price_paise is None:
        raise Unavailable("Enterprise plans are set up by contract. Contact sales.", code="contact_sales")
    online = providers.configured() is not None
    if online and old.price_paise is not None and new.price_paise > old.price_paise:
        raise LimitExceeded("This plan starts after payment. Use checkout.", code="payment_required")
    if new.price_paise > (old.price_paise or 0) and get_settings().env == "production" and not online:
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
    if online:
        schedule_plan(sub, key)
    else:
        switch_plan(db, sub, key)
    return sub


def schedule_plan(sub: Subscription, key: str) -> None:
    """A cheaper plan starts next month. This month is used, and paid, as agreed."""
    sub.next_plan, sub.change_at = key, month_start(month_start() + timedelta(days=32))


def switch_plan(db: Session, sub: Subscription, key: str) -> None:
    start, end = previous_month()
    created = db.scalar(select(Organization.created_at).where(Organization.id == sub.organization_id))
    if sub.plan != "free" and created < end:
        generate_invoice(db, sub.organization_id, start, end)  # last month is billed by the plan it was used with
    sub.plan = key
    if sub.spending_cap_inr is not None and sub.spending_cap_inr * 100 < (PLANS[key].price_paise or 0) or key == "free":
        sub.spending_cap_inr = None  # back to the safe default: stop at the allowance


def cancel(db: Session, org_id: str) -> Subscription:
    """Never refused, whatever is in use: afterwards nothing can be added beyond the Free plan's limits."""
    lock(db, org_id, "billing")
    sub = subscription(db, org_id)
    if sub.plan == "free":
        raise Conflict("The Free plan has nothing to cancel.")
    if PLANS[sub.plan].price_paise is None:
        raise Unavailable("Enterprise plans are set up by contract. Contact sales.", code="contact_sales")
    schedule_plan(sub, "free")
    return sub


def keep_plan(db: Session, org_id: str) -> Subscription:
    lock(db, org_id, "billing")
    sub = subscription(db, org_id)
    sub.next_plan = sub.change_at = None
    return sub


def paid_in_advance(db: Session, org_id: str, start: datetime) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(Invoice.amount_paise), 0)).where(
        Invoice.organization_id == org_id, Invoice.kind == "upgrade", Invoice.status == "paid", Invoice.period_start == start)))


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
    found = db.scalar(select(Invoice).where(Invoice.organization_id == org_id, Invoice.period_start == start,
                                            Invoice.kind == "monthly"))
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
    if paid := min(paid_in_advance(db, org_id, start), plan.price_paise or 0):
        lines.append({"kind": "credit", "description": "Paid when the plan started", "amount_paise": -paid})
    amount = sum(x["amount_paise"] for x in lines)
    online = providers.configured() is not None
    if online and 0 < amount < SMALLEST_PAISE:
        lines.append({"kind": "waived", "description": "Too small to collect", "amount_paise": -amount})
        amount = 0
    invoice = Invoice(organization_id=org_id, period_start=start, period_end=end, lines=lines, amount_paise=amount,
                      status="draft" if not online else "open" if amount else "paid",
                      due_at=now() + PAY_WITHIN if online and amount else None)
    db.add(invoice)
    db.flush()
    if online and amount:
        notify(db, organization_id=org_id, event="billing.payment_due", title=f"Your OmniQA invoice for {start:%B %Y}",
               body=f"{amount / 100:,.2f} INR, to be paid by {invoice.due_at:%d %B %Y}.", url="/settings/usage",
               data={"invoice_id": invoice.id, "amount_paise": amount, "due_at": invoice.due_at}, dedup_key=f"invoice:{invoice.id}")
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
            sub = subscription(db, org_id)
            if sub.next_plan and sub.change_at <= now():
                old, key = sub.plan, sub.next_plan
                switch_plan(db, sub, key)
                sub.next_plan = sub.change_at = None
                db.add(AuditEvent(organization_id=org_id, actor_type="system", actor_id="billing", action="billing.plan_changed",
                                  target_type="subscription", target_id=sub.id, data={"old": old, "new": key}))
    return len(ids)
