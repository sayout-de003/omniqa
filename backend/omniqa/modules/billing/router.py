from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Invoice, Payment
from ..auth.service import rate_limit
from ..ci.router import read_body
from ..usage.plans import PLANS
from ..usage.service import subscription
from . import payments, providers, service

router = APIRouter(prefix="/billing")


class PlanOut(BaseModel):
    key: str
    name: str
    price_inr: float | None = Field(description="Per month before tax. null = by contract")
    limits: dict[str, float | None] = Field(description="Counts, then monthly meters. null = no limit")
    features: list[str]


class SubscriptionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    plan: str
    status: str
    period_start: datetime
    period_end: datetime | None
    spending_cap_inr: int | None
    limits_override: dict[str, Any]
    next_plan: str | None = Field(description="Plan that starts at change_at. free = cancelled")
    change_at: datetime | None
    past_due_since: datetime | None = Field(description="Set while an invoice is overdue. Runs stop 14 days later")
    payment_provider: str | None = Field(None, description="razorpay | stripe. null = plans change without online payment")


class PlanIn(BaseModel):
    plan: Literal["free", "developer", "startup", "growth", "business", "enterprise"]


class CapIn(BaseModel):
    spending_cap_inr: int | None = Field(ge=0, le=100_000_000, description="null = stop when the allowance is used up")


class InvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    period_start: datetime
    period_end: datetime
    amount_paise: int
    lines: list[dict[str, Any]]
    status: str = Field(description="draft | open | paid | void")
    kind: str = Field(description="monthly | upgrade")
    due_at: datetime | None
    paid_at: datetime | None


class CheckoutIn(BaseModel):
    plan: Literal["developer", "startup", "growth", "business"]


class CheckoutOut(BaseModel):
    payment_id: str
    invoice_id: str
    amount_paise: int
    checkout_url: str = Field(description="The provider's page. Send the browser there with a normal navigation")
    expires_at: datetime


class PaymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    invoice_id: str
    provider: str
    amount_paise: int
    status: str = Field(description="creating | open | paid | failed | expired")
    paid_at: datetime | None
    detail: str = Field(description="What went wrong, such as another amount than the invoice asks for")


def _sub(row) -> SubscriptionOut:
    provider = providers.configured()
    return SubscriptionOut.model_validate(row).model_copy(update={"payment_provider": provider.name if provider else None})


def _checkout(ctx: Ctx, invoice: Invoice) -> CheckoutOut:
    p = payments.open_checkout(ctx.db, invoice)
    ctx.audit("billing.checkout_opened", "payment", p.id, invoice_id=invoice.id, amount_paise=p.amount_paise)
    return CheckoutOut(payment_id=p.id, invoice_id=invoice.id, amount_paise=p.amount_paise, checkout_url=p.checkout_url,
                       expires_at=p.expires_at)


@router.get("/plans", response_model=PageOut[PlanOut])
def list_plans(ctx: Annotated[Ctx, Depends(require("org:read"))]):
    return {"items": [
        PlanOut(key=p.key, name=p.name, price_inr=None if p.price_paise is None else p.price_paise / 100,
                limits={"projects": p.projects, "members": p.members, "local_agents": p.local_agents,
                        "concurrent_runs": p.concurrent_runs, **p.monthly}, features=sorted(p.features))
        for p in PLANS.values()]}


@router.get("/subscription", response_model=SubscriptionOut)
def get_subscription(ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return _sub(subscription(ctx.db, ctx.org_id))


@router.post("/plan", response_model=SubscriptionOut)
def change_plan(body: PlanIn, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    """With a payment provider, a higher plan answers 402 `payment_required` (use /billing/checkout), and a lower one is
    planned for the end of the month."""
    old = subscription(ctx.db, ctx.org_id).plan
    sub = service.change_plan(ctx.db, ctx.org_id, body.plan)
    ctx.audit("billing.plan_changed", "subscription", sub.id, old=old, new=sub.plan, next=sub.next_plan)
    return _sub(sub)


@router.post("/checkout", response_model=CheckoutOut)
def checkout(body: CheckoutIn, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    """Pays the first month of a higher plan. The plan starts when the provider confirms the payment."""
    return _checkout(ctx, payments.upgrade_invoice(ctx.db, ctx.org_id, body.plan))


@router.post("/cancel", response_model=SubscriptionOut)
def cancel(ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    """Back to the Free plan at the end of the month. Open invoices stay due."""
    sub = service.cancel(ctx.db, ctx.org_id)
    ctx.audit("billing.cancelled", "subscription", sub.id, plan=sub.plan, change_at=sub.change_at.isoformat())
    return _sub(sub)


@router.delete("/cancel", response_model=SubscriptionOut)
def keep_plan(ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    sub = service.keep_plan(ctx.db, ctx.org_id)
    ctx.audit("billing.cancellation_undone", "subscription", sub.id, plan=sub.plan)
    return _sub(sub)


@router.put("/spending-cap", response_model=SubscriptionOut)
def set_spending_cap(body: CapIn, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    sub = service.set_spending_cap(ctx.db, ctx.org_id, body.spending_cap_inr)
    ctx.audit("billing.spending_cap_changed", "subscription", sub.id, spending_cap_inr=body.spending_cap_inr)
    return _sub(sub)


@router.get("/invoices", response_model=PageOut[InvoiceOut])
def list_invoices(page: Page, ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return paginate(ctx.db, select(Invoice).where(Invoice.organization_id == ctx.org_id), Invoice, page,
                    InvoiceOut.model_validate)


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def get_invoice(invoice_id: str, ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return ctx.get(Invoice, invoice_id)


@router.post("/invoices/{invoice_id}/pay", response_model=CheckoutOut)
def pay_invoice(invoice_id: str, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    return _checkout(ctx, ctx.get(Invoice, invoice_id))


@router.get("/payments/{payment_id}", response_model=PaymentOut)
def get_payment(payment_id: str, ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return ctx.get(Payment, payment_id)


@router.post("/payments/{payment_id}/refresh", response_model=PaymentOut)
def refresh_payment(payment_id: str, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    """Asks the provider. For the page people come back to: /settings/usage?payment=<id>"""
    rate_limit("payment-refresh", ctx.org_id, limit=30, window_seconds=300)
    row = ctx.get(Payment, payment_id)
    ctx.db.commit()  # settling uses its own transaction
    payments.refresh(row)
    ctx.db.refresh(row)
    return row


@router.post("/webhooks/{provider}", include_in_schema=False)
async def webhook(provider: str, request: Request) -> dict[str, bool]:
    adapter = providers.by_name(provider)
    event = adapter.parse_webhook(request.headers, await read_body(request))
    if event:
        await run_in_threadpool(payments.settle, provider, event)
    return {"ok": True}
