"""Payments with a stand-in provider, cost estimates, key rotation and dedicated workers."""

import json
from datetime import timedelta

import pytest
from enterprise_helpers import CSRF, add_member, sign_in
from omniqa import admin
from omniqa.core import rotation
from omniqa.core.config import get_settings
from omniqa.core.crypto import decrypt, encrypt
from omniqa.core.errors import LimitExceeded
from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from omniqa.modules.billing import payments, providers, service
from omniqa.modules.jobs import service as jobs
from omniqa.modules.usage import service as usage
from omniqa_contracts.protocol import LeaseRequest
from pydantic import SecretStr
from sqlalchemy import delete, select


class FakeProvider:
    name = "stripe"

    def __init__(self):
        self.made, self.states = [], {}

    def create_checkout(self, payment_id, amount_paise, description, return_url):
        self.made.append(payment_id)
        return providers.Checkout(f"cs_{payment_id}", f"https://pay.example/{payment_id}", m.now() + timedelta(hours=20))

    def fetch(self, external_id):
        return self.states[external_id]


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(providers, "configured", lambda: fake)
    monkeypatch.setattr(providers, "by_name", lambda _name: fake)
    return fake


def set_plan(org, plan: str, **fields) -> None:
    with tenant_session(org.org_id) as db:
        for k, v in ({"plan": plan} | fields).items():
            setattr(usage.subscription(db, org.org_id), k, v)


def sub(client, org) -> dict:
    return client.get("/api/v1/billing/subscription", headers=org.headers).json()


def checkout(client, org, plan="startup") -> dict:
    r = client.post("/api/v1/billing/checkout", json={"plan": plan}, headers=org.headers)
    assert r.status_code == 200, r.text
    return r.json()


def event(c: dict, outcome="paid", **kw) -> providers.PaymentEvent:
    return providers.PaymentEvent(**({"payment_id": c["payment_id"], "external_id": f"cs_{c['payment_id']}", "outcome": outcome,
                                      "amount_paise": c["amount_paise"], "currency": "INR"} | kw))


def test_a_higher_plan_starts_only_when_it_is_paid(client, make_org, provider):
    org = make_org()
    set_plan(org, "free")
    r = client.post("/api/v1/billing/plan", json={"plan": "startup"}, headers=org.headers)
    assert r.status_code == 402 and r.json()["error"]["code"] == "payment_required"
    c = checkout(client, org)
    assert c["amount_paise"] == 399_900 and checkout(client, org)["payment_id"] == c["payment_id"]  # a second click
    for bad in (event(c, amount_paise=100), event(c, currency="USD"), event(c, external_id="cs_other"), event(c, "open"),
                event(c, payment_id="pay_unknown")):
        payments.settle("stripe", bad)
        assert sub(client, org)["plan"] == "free"
    payments.settle("razorpay", event(c))  # signed by another provider
    assert sub(client, org)["plan"] == "free"
    for _ in range(2):  # webhooks arrive twice
        payments.settle("stripe", event(c))
    payments.settle("stripe", event(c, "expired"))  # and late
    assert sub(client, org)["plan"] == "startup"
    assert client.get(f"/api/v1/billing/payments/{c['payment_id']}", headers=org.headers).json()["status"] == "paid"
    more = checkout(client, org, "growth")
    assert more["amount_paise"] == 999_900 - 399_900
    with tenant_session(org.org_id) as db:
        start = usage.month_start()
        invoice = service.generate_invoice(db, org.org_id, start, start + timedelta(days=31))
        assert (invoice.amount_paise, invoice.status) == (0, "paid")  # this month was paid at the start


def test_other_organizations_cannot_see_or_pay(client, make_org, provider):
    org, other = make_org(), make_org()
    set_plan(org, "free")
    c = checkout(client, org)
    for method, path in (("GET", f"payments/{c['payment_id']}"), ("POST", f"payments/{c['payment_id']}/refresh"),
                         ("POST", f"invoices/{c['invoice_id']}/pay")):
        assert client.request(method, f"/api/v1/billing/{path}", headers=other.headers).status_code == 404
    sign_in(client, add_member(org, f"{new_id('v')}@example.com", "viewer"))
    r = client.post("/api/v1/billing/checkout", json={"plan": "startup"}, headers=CSRF | {"X-Organization-Id": org.org_id})
    assert r.status_code == 403


def test_a_lost_webhook_is_made_up_for(client, make_org, provider):
    org = make_org()
    set_plan(org, "free")
    c = checkout(client, org)
    provider.states[f"cs_{c['payment_id']}"] = event(c)
    r = client.post(f"/api/v1/billing/payments/{c['payment_id']}/refresh", headers=org.headers)
    assert r.json()["status"] == "paid" and sub(client, org)["plan"] == "startup"


def test_unpaid_invoices_get_a_grace_period_then_stop_runs(client, make_org, provider):
    org = make_org()
    args = {"organization_id": org.org_id, "project_id": org.project_id}
    start, end = service.previous_month()
    with tenant_session(org.org_id) as db:
        invoice = service.generate_invoice(db, org.org_id, start, end)
        assert invoice.status == "open" and invoice.due_at
        payments.update_standing(db, org.org_id)
        assert usage.subscription(db, org.org_id).status == "active"
        invoice.due_at = m.now() - timedelta(minutes=1)
        db.flush()
        payments.update_standing(db, org.org_id)
        s = usage.subscription(db, org.org_id)
        assert s.status == "past_due"
        usage.check_run_allowed(db, **args)
        s.past_due_since = m.now() - timedelta(days=15)
        db.flush()
        payments.update_standing(db, org.org_id)
        with pytest.raises(LimitExceeded) as e:
            usage.check_run_allowed(db, **args)
        assert e.value.code == "subscription_inactive"
    c = client.post(f"/api/v1/billing/invoices/{invoice.id}/pay", headers=org.headers).json()
    payments.settle("stripe", event(c))
    assert sub(client, org)["status"] == "active" and sub(client, org)["past_due_since"] is None


def test_cancellation_takes_effect_after_the_month_and_can_be_undone(client, make_org, provider):
    org = make_org()
    r = client.post("/api/v1/billing/cancel", headers=org.headers).json()
    assert (r["plan"], r["next_plan"]) == ("growth", "free") and r["change_at"]
    assert client.delete("/api/v1/billing/cancel", headers=org.headers).json()["next_plan"] is None
    client.post("/api/v1/billing/cancel", headers=org.headers)
    with system_session() as db:
        db.get(m.Organization, org.org_id).created_at = m.now() - timedelta(days=70)
        db.scalar(select(m.Subscription).where(m.Subscription.organization_id == org.org_id)).change_at = m.now()
    service.generate_all_invoices()
    after = sub(client, org)
    assert (after["plan"], after["next_plan"]) == ("free", None)
    invoices = client.get("/api/v1/billing/invoices", headers=org.headers).json()["items"]
    assert [i["amount_paise"] for i in invoices] == [999_900]  # the last month is still owed


def test_webhooks_need_a_configured_provider_and_a_signature(client, monkeypatch):
    assert client.post("/api/v1/billing/webhooks/stripe", content=b"{}").status_code == 404
    monkeypatch.setattr(get_settings(), "stripe_webhook_secret", SecretStr("whsec"))
    assert client.post("/api/v1/billing/webhooks/stripe", content=b"{}").status_code == 401


# ---------------------------------------------------------------- cost estimate
def test_estimate_says_its_basis_and_stops_a_run_that_would_not_fit(client, make_org):
    org = make_org()
    url = f"/api/v1/usage/projects/{org.project_id}/estimate"
    first = client.get(url, headers=org.headers).json()
    assert first["basis"] == "budget" and first["typical_cost_inr"] is None and first["exceeded"] == []
    with tenant_session(org.org_id) as db:
        for i, seconds in enumerate((100, 200, 900)):
            run = m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, status="completed")
            db.add(run)
            db.flush()
            usage.record_usage(db, organization_id=org.org_id, project_id=org.project_id, run_id=run.id, meter="browser_seconds",
                               quantity=seconds, idempotency_key=f"{run.id}:{i}")
    e = client.get(url, headers=org.headers).json()
    browser = next(x for x in e["meters"] if x["meter"] == "browser_seconds")
    assert (e["basis"], e["runs"], browser["typical"], browser["high"]) == ("past_runs", 3, 200, 900)
    args = {"organization_id": org.org_id, "project_id": org.project_id}
    with tenant_session(org.org_id) as db:
        db.get(m.Project, org.project_id).budgets = {"monthly_browser_seconds": 1350}  # 1200 are used
        db.flush()
        usage.check_run_allowed(db, **args)
        with pytest.raises(LimitExceeded) as error:
            usage.check_run_allowed(db, **args, kind="full")
        assert error.value.code == "estimate_exceeds_budget"
        usage.check_run_allowed(db, **args, kind="discovery")  # no experience with this kind
    assert client.get(url, headers=make_org().headers).status_code == 404


# ---------------------------------------------------------------- master key and workers
def test_master_key_rotation_can_be_interrupted_and_repeated(make_org, monkeypatch, capsys):
    org, s = make_org(), get_settings()
    ids = [new_id("int") for _ in range(3)]
    with system_session() as db:
        for i in ids:
            db.add(m.Integration(id=i, organization_id=org.org_id, kind="webhook", name="x",
                                 secret=encrypt(org.org_id, f"integration:{i}", json.dumps({"n": i}))))
    old = s.master_key.get_secret_value()
    monkeypatch.setattr(s, "master_keys_previous", SecretStr(json.dumps({"1": old})))
    monkeypatch.setattr(s, "master_key", SecretStr("new-master-key-" + "n" * 32))
    monkeypatch.setattr(s, "master_key_version", 2)
    monkeypatch.setattr(rotation, "BATCH", 1)
    try:
        assert next(rotation.reencrypt(org.org_id))[1] == 1  # stopped after the first batch
        assert rotation.remaining(org.org_id) == {"v2:1:": 2, "v2:2:": 1}
        assert sum(c for _, c, _ in rotation.reencrypt(org.org_id)) == 2
        assert rotation.remaining(org.org_id) == {"v2:2:": 3}
        assert sum(c for _, c, _ in rotation.reencrypt(org.org_id)) == 0
        with system_session() as db:
            for i in ids:
                assert json.loads(decrypt(org.org_id, f"integration:{i}", db.get(m.Integration, i).secret)) == {"n": i}
        admin.main(["rotate-keys", "--check"])
        assert "version 2" in capsys.readouterr().out
    finally:  # other tests of this worker share the database but not the new key
        with system_session() as db:
            for i in ids:
                db.delete(db.get(m.Integration, i))


def test_dedicated_workers_and_the_shared_pool_do_not_mix(make_org, monkeypatch):
    org, other = make_org(), make_org()
    key = "dedicated-worker-key-" + "d" * 32
    monkeypatch.setattr(get_settings(), "dedicated_worker_keys", SecretStr(json.dumps({org.org_id: key})))
    operation = f"test.{new_id('op')[-20:]}"
    with system_session() as db:
        for o in (org, other):
            db.add(m.TestJob(organization_id=o.org_id, project_id=o.project_id, idempotency_key=new_id("k"), operation=operation, payload={}))
    request = LeaseRequest.model_construct(operations=[operation], worker_name="w", worker_version="1", protocol_version="1.0")
    shared, own = jobs.WorkerIdentity(), jobs.authenticate_worker(key)
    assert own == jobs.WorkerIdentity(organization_id=org.org_id)
    assert [jobs._claim(w, request)[0] for w in (shared, own)] == [other.org_id, org.org_id]
    assert jobs._claim(shared, request) is None and jobs._claim(own, request) is None
    with system_session() as db:  # they have no real payload for the maintenance tests to read
        db.execute(delete(m.TestJob).where(m.TestJob.operation == operation))
