"""From an invoice to money and back. Rules:
- A plan above the current one starts when its first month is paid, never before.
- Webhooks can arrive twice, late or out of order. `settle` looks only at the stored state under a lock, and "paid" is final.
- An unpaid monthly invoice makes the subscription `past_due` after its due date. Runs stop after the grace period.
"""

from datetime import datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.errors import AppError, Conflict, Invalid, LimitExceeded, Unavailable
from ...core.tenancy import system_session, tenant_session
from ...db.models import AuditEvent, Invoice, Organization, Payment, Subscription, now
from ..notifications.service import notify
from ..usage.plans import PLANS
from ..usage.service import lock, month_start, subscription
from . import providers, service

log = structlog.get_logger()
GRACE = timedelta(days=14)


def _audit(db: Session, org_id: str, action: str, target: Payment | Invoice | Subscription, **data) -> None:
    db.add(AuditEvent(organization_id=org_id, actor_type="system", actor_id="billing", action=action,
                      target_type=type(target).__name__.lower(), target_id=target.id, data=data))


def upgrade_invoice(db: Session, org_id: str, key: str) -> Invoice:
    """The first month of a higher plan, to be paid now. Later months are invoiced at their end."""
    if providers.configured() is None:
        raise Unavailable("Online payment is not available: no payment provider is configured.", code="payments_unavailable")
    lock(db, org_id, "billing")
    sub = subscription(db, org_id)
    new, old = PLANS[key], PLANS[sub.plan]
    if new.price_paise is None or old.price_paise is None:
        raise Unavailable("Enterprise plans are set up by contract. Contact sales.", code="contact_sales")
    if new.price_paise <= old.price_paise:
        raise Invalid("That plan does not cost more than the current one. Change to it without a payment.")
    if sub.status != "active":
        raise LimitExceeded("Pay the open invoices first.", code="invoice_overdue")
    start = month_start()
    amount = new.price_paise - service.paid_in_advance(db, org_id, start)
    found = db.scalar(select(Invoice).where(
        Invoice.organization_id == org_id, Invoice.kind == "upgrade", Invoice.status == "open", Invoice.plan == key,
        Invoice.period_start == start, Invoice.amount_paise == amount))
    if found:
        return found
    invoice = Invoice(organization_id=org_id, period_start=start, period_end=month_start(start + timedelta(days=32)),
                      amount_paise=amount, status="open", kind="upgrade", plan=key,
                      lines=[{"kind": "plan", "description": f"{new.name} plan, first month", "amount_paise": amount}])
    db.add(invoice)
    db.flush()
    return invoice


def open_checkout(db: Session, invoice: Invoice) -> Payment:
    """Commits before it calls the provider: a payment that exists there must never be unknown here."""
    provider, org_id = providers.configured(), invoice.organization_id
    if provider is None:
        raise Unavailable("Online payment is not available: no payment provider is configured.", code="payments_unavailable")
    lock(db, org_id, "billing")
    db.refresh(invoice)
    if invoice.status != "open":
        raise Conflict("This invoice is paid already." if invoice.status == "paid" else "This invoice cannot be paid.")
    for p in db.scalars(select(Payment).where(Payment.invoice_id == invoice.id, Payment.status.in_(("creating", "open")))):
        if p.status == "open" and p.expires_at > now() + timedelta(minutes=5) and p.provider == provider.name:
            return p
        if p.status == "creating" and p.created_at > now() - timedelta(minutes=1):
            raise Conflict("A payment page is being created. Try again in a minute.", code="checkout_in_progress")
    payment = Payment(organization_id=org_id, invoice_id=invoice.id, provider=provider.name, amount_paise=invoice.amount_paise)
    db.add(payment)
    db.flush()
    description = f"OmniQA {invoice.period_start:%B %Y}" if invoice.kind == "monthly" else f"OmniQA {PLANS[invoice.plan].name} plan"
    db.commit()
    try:
        checkout = provider.create_checkout(payment.id, payment.amount_paise, description,
                                            f"{get_settings().dashboard_url.rstrip('/')}/settings/usage?payment={payment.id}")
    except AppError as e:
        payment.status, payment.detail = "failed", e.message
        db.commit()
        raise
    payment = db.scalar(select(Payment).where(Payment.id == payment.id).with_for_update()
                        .execution_options(populate_existing=True))
    payment.external_id, payment.checkout_url, payment.expires_at = checkout.external_id, checkout.url, checkout.expires_at
    if payment.status == "creating":  # else a very fast webhook was here first
        payment.status = "open"
    db.flush()
    return payment


def settle(provider: str, event: providers.PaymentEvent) -> None:
    """Applies what the provider says. The caller has verified that it really comes from the provider."""
    with system_session() as db:
        payment = db.scalar(select(Payment).where(Payment.id == event.payment_id, Payment.provider == provider))
        if payment is None or payment.external_id not in (None, event.external_id):
            log.info("payment_event_ignored", provider=provider)  # the account may sell other things too
            return
        org_id = payment.organization_id
    with tenant_session(org_id) as db:
        lock(db, org_id, "billing")
        payment = db.scalar(select(Payment).where(Payment.id == event.payment_id).with_for_update())
        if payment.status == "paid" or event.outcome == "open":
            return
        if event.outcome != "paid":
            payment.status = event.outcome
            _audit(db, org_id, "billing.payment_failed", payment, outcome=event.outcome)
            if event.outcome == "failed":
                notify(db, organization_id=org_id, event="billing.payment_due", title="A payment failed",
                       body="The payment for your OmniQA invoice did not go through. Please try again.", url="/settings/usage",
                       data={"payment_id": payment.id, "invoice_id": payment.invoice_id}, dedup_key=f"payment-failed:{payment.id}")
            return
        if event.amount_paise != payment.amount_paise or event.currency != "INR":
            payment.detail = f"Paid {event.amount_paise} {event.currency}, expected {payment.amount_paise} INR"
            log.error("payment_amount_mismatch", payment_id=payment.id)
            _audit(db, org_id, "billing.payment_mismatch", payment, amount=event.amount_paise, currency=event.currency)
            return
        payment.status, payment.paid_at, payment.external_id = "paid", now(), event.external_id
        invoice = db.get(Invoice, payment.invoice_id)
        if invoice.status == "paid":
            payment.detail = "The invoice was paid already. Refund this payment."
            log.error("payment_duplicate", payment_id=payment.id)
            _audit(db, org_id, "billing.payment_duplicate", payment, invoice_id=invoice.id)
            return
        invoice.status, invoice.paid_at = "paid", now()
        _audit(db, org_id, "billing.invoice_paid", invoice, payment_id=payment.id, amount_paise=invoice.amount_paise)
        sub = subscription(db, org_id)
        if invoice.kind == "upgrade":
            old = sub.plan
            if (PLANS[old].price_paise is not None) and PLANS[old].price_paise < PLANS[invoice.plan].price_paise:
                service.switch_plan(db, sub, invoice.plan)
                sub.next_plan = sub.change_at = None
                _audit(db, org_id, "billing.plan_changed", sub, old=old, new=invoice.plan)
            # The month that was bought is the one in which the plan starts.
            invoice.period_start, invoice.period_end = month_start(), month_start(month_start() + timedelta(days=32))
        db.flush()
        update_standing(db, org_id)


def refresh(payment: Payment) -> None:
    """Asks the provider, for webhooks that were lost or cannot reach this server."""
    if payment.status == "open" and payment.external_id:
        settle(payment.provider, providers.by_name(payment.provider).fetch(payment.external_id))


def overdue(db: Session, org_id: str) -> datetime | None:
    return db.scalar(select(Invoice.due_at).where(
        Invoice.organization_id == org_id, Invoice.status == "open", Invoice.due_at < now()).order_by(Invoice.due_at).limit(1))


def update_standing(db: Session, org_id: str) -> None:
    """active -> past_due -> suspended, and back to active as soon as nothing is overdue."""
    sub = subscription(db, org_id)
    since = overdue(db, org_id)
    if since is None:
        if sub.past_due_since:
            sub.status, sub.past_due_since = "active", None
            _audit(db, org_id, "billing.reactivated", sub)
        return
    # The grace period starts when we say so, not at the due date: the daily check may have been down.
    sub.past_due_since = sub.past_due_since or now()
    status = "suspended" if now() - sub.past_due_since >= GRACE else "past_due"
    if status == sub.status:
        return
    sub.status = status
    _audit(db, org_id, f"billing.{status}", sub)
    until = sub.past_due_since + GRACE
    notify(db, organization_id=org_id, event="billing.payment_due",
           title="OmniQA runs are stopped" if status == "suspended" else "An OmniQA invoice is overdue",
           body="An invoice is still unpaid. New runs start again as soon as it is paid. Your data is kept." if status == "suspended"
           else f"Please pay it before {until:%d %B %Y}. After that, new runs stop.", url="/settings/usage",
           data={"status": status, "grace_ends_at": until}, dedup_key=f"{status}:{sub.past_due_since:%Y-%m-%d}")


def check_payments() -> int:
    """Daily: catch up with the provider, forget abandoned upgrades, and move overdue subscriptions along."""
    with system_session() as db:
        waiting = db.scalars(select(Payment).where(Payment.status == "open")).all()
        orgs = db.scalars(select(Subscription.organization_id).join(
            Organization, Organization.id == Subscription.organization_id).where(Organization.deleted_at.is_(None))
            .where(Subscription.past_due_since.is_not(None) | Subscription.organization_id.in_(
                select(Invoice.organization_id).where(Invoice.status == "open")))).all()
    failures = 0
    for p in waiting:
        try:
            refresh(p)
        except (AppError, KeyError) as e:  # one bad payment must not stop the others
            failures += 1
            log.error("payment_refresh_failed", payment_id=p.id, error=type(e).__name__)
    for org_id in orgs:
        with tenant_session(org_id) as db:
            lock(db, org_id, "billing")
            for invoice in db.scalars(select(Invoice).where(
                    Invoice.organization_id == org_id, Invoice.kind == "upgrade", Invoice.status == "open",
                    Invoice.created_at < now() - timedelta(days=3))):
                invoice.status = "void"
            db.flush()
            # Without a provider nobody can pay online, so nobody is cut off for it either.
            if providers.configured() is not None:
                update_standing(db, org_id)
    return failures
