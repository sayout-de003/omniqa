"""Hosted checkouts of payment providers. Customers type card data on the provider's own page; it never reaches OmniQA.

A provider turns an amount into an address to pay at, and a signed webhook into a `PaymentEvent`. What a payment does to
invoices and plans is in payments.py and is the same for all of them. Prices are in Indian rupees, amounts in paise.
"""

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
import structlog

from ...core.config import Settings, get_settings
from ...core.errors import NotFound, Unauthenticated, Unavailable

log = structlog.get_logger()
CHECKOUT_HOURS = 23  # Stripe allows at most 24


@dataclass(frozen=True)
class Checkout:
    external_id: str
    url: str
    expires_at: datetime


@dataclass(frozen=True)
class PaymentEvent:
    payment_id: str  # ours, "" if the provider's object is not from OmniQA
    external_id: str
    outcome: Literal["paid", "failed", "expired", "open"]
    amount_paise: int
    currency: str


class Provider(Protocol):
    name: str

    def create_checkout(self, payment_id: str, amount_paise: int, description: str, return_url: str) -> Checkout: ...
    def parse_webhook(self, headers: Mapping[str, str], body: bytes) -> PaymentEvent | None: ...
    def fetch(self, external_id: str) -> PaymentEvent: ...


def _call(name: str, method: str, url: str, auth: tuple[str, str], **kw) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=20, follow_redirects=False) as c:
            r = c.request(method, url, auth=auth, **kw)
        body = r.json()
    except (httpx.HTTPError, ValueError) as e:
        log.error("payment_provider_unreachable", provider=name, error=type(e).__name__)
        raise Unavailable("The payment provider cannot be reached. Try again in a minute.", code="payment_provider") from None
    if r.status_code >= 300 or not isinstance(body, dict):
        error = body.get("error") if isinstance(body, dict) else None
        log.error("payment_provider_refused", provider=name, status=r.status_code,
                  code=error.get("code") if isinstance(error, dict) else None)
        raise Unavailable("The payment provider refused the request. Contact support.", code="payment_provider")
    return body


def _signed(secret: str, message: bytes, given: str) -> bool:
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), given.encode())


def _load(body: bytes) -> dict[str, Any]:
    try:
        event = json.loads(body)
    except ValueError:
        event = None
    if not isinstance(event, dict):
        raise Unauthenticated("Invalid webhook")
    return event


class Razorpay:
    """Payment Links: https://razorpay.com/docs/api/payments/payment-links/"""

    name = "razorpay"
    base = "https://api.razorpay.com/v1/payment_links"
    outcomes = {"paid": "paid", "cancelled": "expired", "expired": "expired"}

    def __init__(self, key_id: str, key_secret: str, webhook_secret: str):
        self.auth, self.webhook_secret = (key_id, key_secret), webhook_secret

    def create_checkout(self, payment_id: str, amount_paise: int, description: str, return_url: str) -> Checkout:
        expires = datetime.now(UTC) + timedelta(hours=CHECKOUT_HOURS)
        link = _call(self.name, "POST", self.base + "/", self.auth, json={
            "amount": amount_paise, "currency": "INR", "accept_partial": False, "description": description,
            "reference_id": payment_id, "expire_by": int(expires.timestamp()), "reminder_enable": False,
            "notify": {"sms": False, "email": False}, "callback_url": return_url, "callback_method": "get"})
        return Checkout(link["id"], link["short_url"], expires)

    def parse_webhook(self, headers: Mapping[str, str], body: bytes) -> PaymentEvent | None:
        if not _signed(self.webhook_secret, body, headers.get("x-razorpay-signature", "")):
            raise Unauthenticated("Invalid webhook signature")
        event = _load(body)
        if not str(event.get("event", "")).startswith("payment_link."):
            return None
        return self._event(event["payload"]["payment_link"]["entity"])

    def fetch(self, external_id: str) -> PaymentEvent:
        return self._event(_call(self.name, "GET", f"{self.base}/{external_id}", self.auth))

    def _event(self, link: dict[str, Any]) -> PaymentEvent:
        return PaymentEvent(link.get("reference_id") or "", link["id"], self.outcomes.get(link["status"], "open"),
                            int(link.get("amount_paid") or 0), link["currency"].upper())


class Stripe:
    """Checkout Sessions: https://docs.stripe.com/api/checkout/sessions"""

    name = "stripe"
    base = "https://api.stripe.com/v1/checkout/sessions"
    version = "2026-12-16.endive"
    tolerance = 300

    def __init__(self, secret_key: str, webhook_secret: str):
        self.auth, self.webhook_secret = (secret_key, ""), webhook_secret

    def create_checkout(self, payment_id: str, amount_paise: int, description: str, return_url: str) -> Checkout:
        expires = datetime.now(UTC) + timedelta(hours=CHECKOUT_HOURS)
        session = _call(self.name, "POST", self.base, self.auth, data={
            "mode": "payment", "client_reference_id": payment_id, "metadata[payment_id]": payment_id,
            "line_items[0][quantity]": "1", "line_items[0][price_data][currency]": "inr",
            "line_items[0][price_data][unit_amount]": str(amount_paise),
            "line_items[0][price_data][product_data][name]": description, "adaptive_pricing[enabled]": "false",
            "success_url": return_url, "cancel_url": return_url, "expires_at": str(int(expires.timestamp())),
        }, headers={"Stripe-Version": self.version, "Idempotency-Key": payment_id})
        return Checkout(session["id"], session["url"], expires)

    def parse_webhook(self, headers: Mapping[str, str], body: bytes) -> PaymentEvent | None:
        parts = [p.strip().partition("=")[::2] for p in headers.get("stripe-signature", "").split(",")]
        sent = next((v for k, v in parts if k == "t"), "")
        if not (sent.isascii() and sent.isdigit()) or len(sent) > 12 or abs(time.time() - int(sent)) > self.tolerance or not any(
                _signed(self.webhook_secret, f"{sent}.".encode() + body, v) for k, v in parts if k == "v1"):
            raise Unauthenticated("Invalid webhook signature")
        event = _load(body)
        kind = str(event.get("type", ""))
        if not kind.startswith("checkout.session."):
            return None
        found = self._event(event["data"]["object"])
        if kind == "checkout.session.async_payment_failed":
            return PaymentEvent(found.payment_id, found.external_id, "failed", found.amount_paise, found.currency)
        return found

    def fetch(self, external_id: str) -> PaymentEvent:
        return self._event(_call(self.name, "GET", f"{self.base}/{external_id}", self.auth,
                                 headers={"Stripe-Version": self.version}))

    def _event(self, session: dict[str, Any]) -> PaymentEvent:
        """`complete` is not yet paid for methods that take days, so only payment_status counts."""
        outcome = "paid" if session["payment_status"] == "paid" else "expired" if session["status"] == "expired" else "open"
        return PaymentEvent(session.get("client_reference_id") or "", session["id"], outcome,
                            int(session.get("amount_total") or 0), (session.get("currency") or "").upper())


def _build(name: str, s: Settings) -> Provider | None:
    if name == "razorpay" and s.razorpay_webhook_secret.get_secret_value():
        return Razorpay(s.razorpay_key_id, s.razorpay_key_secret.get_secret_value(), s.razorpay_webhook_secret.get_secret_value())
    if name == "stripe" and s.stripe_webhook_secret.get_secret_value():
        return Stripe(s.stripe_secret_key.get_secret_value(), s.stripe_webhook_secret.get_secret_value())
    return None


def configured() -> Provider | None:
    """The provider for new payments. None = OmniQA takes no payments."""
    s = get_settings()
    return _build(s.payment_provider, s)


def by_name(name: str) -> Provider:
    """Also a provider that was used before: its last payments still arrive while its secrets are set."""
    provider = _build(name, get_settings())
    if provider is None:
        raise NotFound("Unknown payment provider")
    return provider
