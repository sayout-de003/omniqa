from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import Unavailable
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Invoice
from ..usage.plans import PLANS
from ..usage.service import subscription
from . import service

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
    status: str


@router.get("/plans", response_model=PageOut[PlanOut])
def list_plans(ctx: Annotated[Ctx, Depends(require("org:read"))]):
    return {"items": [
        PlanOut(key=p.key, name=p.name, price_inr=None if p.price_paise is None else p.price_paise / 100,
                limits={"projects": p.projects, "members": p.members, "local_agents": p.local_agents,
                        "concurrent_runs": p.concurrent_runs, **p.monthly}, features=sorted(p.features))
        for p in PLANS.values()]}


@router.get("/subscription", response_model=SubscriptionOut)
def get_subscription(ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return subscription(ctx.db, ctx.org_id)


@router.post("/plan", response_model=SubscriptionOut)
def change_plan(body: PlanIn, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    old = subscription(ctx.db, ctx.org_id).plan
    sub = service.change_plan(ctx.db, ctx.org_id, body.plan)
    ctx.audit("billing.plan_changed", "subscription", sub.id, old=old, new=sub.plan)
    return sub


@router.put("/spending-cap", response_model=SubscriptionOut)
def set_spending_cap(body: CapIn, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    sub = service.set_spending_cap(ctx.db, ctx.org_id, body.spending_cap_inr)
    ctx.audit("billing.spending_cap_changed", "subscription", sub.id, spending_cap_inr=body.spending_cap_inr)
    return sub


@router.get("/invoices", response_model=PageOut[InvoiceOut])
def list_invoices(page: Page, ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return paginate(ctx.db, select(Invoice).where(Invoice.organization_id == ctx.org_id), Invoice, page,
                    InvoiceOut.model_validate)


@router.get("/invoices/{invoice_id}", response_model=InvoiceOut)
def get_invoice(invoice_id: str, ctx: Annotated[Ctx, Depends(require("billing:read"))]):
    return ctx.get(Invoice, invoice_id)


@router.post("/invoices/{invoice_id}/pay", status_code=204)
def pay_invoice(invoice_id: str, ctx: Annotated[Ctx, Depends(require("billing:manage"))]):
    ctx.get(Invoice, invoice_id)
    raise Unavailable("Online payment is not available: no payment provider is configured.",
                      code="payments_unavailable")
