import hashlib
import hmac
import json
import time

import httpx
import pytest
import respx
from omniqa.core.errors import Unauthenticated, Unavailable
from omniqa.modules.billing.providers import Razorpay, Stripe

RAZORPAY, STRIPE = Razorpay("key", "secret", "whsec"), Stripe("sk", "whsec")


def mac(message: bytes, secret="whsec") -> str:
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def link(**kw) -> dict:
    return {"id": "plink_1", "reference_id": "pay_1", "status": "paid", "amount": 99900, "amount_paid": 99900, "currency": "INR"} | kw


def test_razorpay_webhook():
    body = json.dumps({"event": "payment_link.paid", "payload": {"payment_link": {"entity": link()}}}).encode()
    e = RAZORPAY.parse_webhook({"x-razorpay-signature": mac(body)}, body)
    assert (e.payment_id, e.external_id, e.outcome, e.amount_paise, e.currency) == ("pay_1", "plink_1", "paid", 99900, "INR")
    for headers, b in (({}, body), ({"x-razorpay-signature": mac(body, "other")}, body), ({"x-razorpay-signature": mac(body)}, body + b" ")):
        with pytest.raises(Unauthenticated):
            RAZORPAY.parse_webhook(headers, b)
    other = b'{"event": "payment.captured"}'
    assert RAZORPAY.parse_webhook({"x-razorpay-signature": mac(other)}, other) is None


def stripe_event(kind="checkout.session.completed", **kw) -> bytes:
    session = {"id": "cs_1", "client_reference_id": "pay_1", "payment_status": "paid", "status": "complete", "amount_total": 99900,
               "currency": "inr"} | kw
    return json.dumps({"type": kind, "data": {"object": session}}).encode()


def signed(body: bytes, at: int | None = None, secret="whsec") -> dict:
    at = at or int(time.time())
    return {"stripe-signature": f"t={at},v1={'0' * 64},v1={mac(f'{at}.'.encode() + body, secret)},v0=x"}


def test_stripe_webhook():
    body = stripe_event()
    assert STRIPE.parse_webhook(signed(body), body).outcome == "paid"
    waiting = stripe_event(payment_status="unpaid")
    assert STRIPE.parse_webhook(signed(waiting), waiting).outcome == "open"  # complete is not paid yet
    failed = stripe_event("checkout.session.async_payment_failed", payment_status="unpaid")
    assert STRIPE.parse_webhook(signed(failed), failed).outcome == "failed"
    old = int(time.time()) - 1000
    only_v0 = {"stripe-signature": signed(body)["stripe-signature"].replace("v1=", "v0=")}
    for headers in ({}, {"stripe-signature": "t=x,v1=y"}, signed(body, old), signed(body, secret="other"), only_v0):
        with pytest.raises(Unauthenticated):
            STRIPE.parse_webhook(headers, body)


@respx.mock
def test_checkouts_carry_our_payment_id_and_the_exact_amount():
    r = respx.post("https://api.razorpay.com/v1/payment_links/").mock(httpx.Response(200, json={"id": "plink_1", "short_url": "https://rzp.io/x"}))
    assert RAZORPAY.create_checkout("pay_1", 99900, "OmniQA", "https://qa/x").url == "https://rzp.io/x"
    sent = json.loads(r.calls[0].request.content)
    assert (sent["amount"], sent["currency"], sent["reference_id"], sent["accept_partial"]) == (99900, "INR", "pay_1", False)
    s = respx.post("https://api.stripe.com/v1/checkout/sessions").mock(httpx.Response(200, json={"id": "cs_1", "url": "https://checkout.stripe.com/x"}))
    assert STRIPE.create_checkout("pay_1", 99900, "OmniQA", "https://qa/x").external_id == "cs_1"
    request = s.calls[0].request
    assert request.headers["idempotency-key"] == "pay_1" and b"unit_amount%5D=99900" in request.content
    s.mock(httpx.Response(401, json={"error": {"code": "bad_key"}}))
    with pytest.raises(Unavailable):
        STRIPE.create_checkout("pay_2", 99900, "OmniQA", "https://qa/x")
