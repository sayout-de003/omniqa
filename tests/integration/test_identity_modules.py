from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from omniqa.core.config import get_settings
from omniqa.core.errors import LimitExceeded
from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from omniqa.modules.auth.service import start_session
from omniqa.modules.notifications import service as notifications
from omniqa.modules.usage import service as usage
from pydantic import SecretStr
from sqlalchemy import select

CSRF = {"X-OmniQA-CSRF": "1"}


def sign_in(client, user_id: str) -> None:
    with system_session() as db:
        token = start_session(db, user_id, ip="", user_agent="")
    client.cookies.set("omniqa_session", token)


def set_plan(org, plan: str, **fields) -> None:
    with tenant_session(org.org_id) as db:
        sub = usage.subscription(db, org.org_id)
        sub.plan = plan
        for k, v in fields.items():
            setattr(sub, k, v)


def use(db, org, meter: str, quantity: float, key: str | None = None) -> None:
    usage.record_usage(db, organization_id=org.org_id, project_id=org.project_id, run_id=None, meter=meter,
                       quantity=quantity, idempotency_key=key or new_id("k"))


# ---------------------------------------------------------------- members
def test_invitation_is_for_one_person_and_works_once(client, make_org):
    org, stranger = make_org(), make_org()
    with system_session() as db:
        guest = m.User(email=f"{new_id('g')}@example.com")
        db.add(guest)
        db.flush()
        guest_id, email = guest.id, guest.email
        viewer = db.scalar(select(m.Role.id).where(m.Role.organization_id == org.org_id, m.Role.key == "viewer"))
    r = client.post(f"/api/v1/organizations/{org.org_id}/members/invite", json={"email": email, "role_id": viewer},
                    headers=org.headers)
    assert r.status_code == 201, r.text
    token = {"token": parse_qs(urlsplit(r.json()["accept_url"]).query)["token"][0]}
    assert client.post("/api/v1/auth/invitations/preview", json=token).json()["email"] == email
    sign_in(client, stranger.user_id)
    assert client.post("/api/v1/auth/invitations/accept", json=token, headers=CSRF).status_code == 403
    sign_in(client, guest_id)
    assert client.post("/api/v1/auth/invitations/accept", json=token, headers=CSRF).status_code == 200
    assert client.post("/api/v1/auth/invitations/accept", json=token, headers=CSRF).status_code == 404
    members = client.get(f"/api/v1/organizations/{org.org_id}/members", headers=org.headers).json()["items"]
    assert {x["role"] for x in members} == {"owner", "viewer"}


def test_custom_role_lifecycle(client, make_org):
    org = make_org()
    base = f"/api/v1/organizations/{org.org_id}/roles"
    role = client.post(base, json={"name": "Release manager", "permissions": ["projects:read"]}, headers=org.headers).json()
    assert client.post(base, json={"name": "x", "permissions": ["made:up"]}, headers=org.headers).status_code == 422
    r = client.patch(f"{base}/{role['id']}", json={"permissions": ["projects:read", "runs:execute"]}, headers=org.headers)
    assert r.json()["permissions"] == ["projects:read", "runs:execute"]
    assert client.delete(f"{base}/{role['id']}", headers=org.headers).status_code == 204


# ---------------------------------------------------------------- projects and environments
def test_project_overview_activity_and_delete(client, make_org):
    org = make_org()
    p = client.post("/api/v1/projects", json={"name": "New", "budgets": {"max_actions": 5}}, headers=org.headers)
    assert p.status_code == 201 and p.json()["budgets"] == {"max_actions": 5}
    url = f"/api/v1/projects/{p.json()['id']}"
    o = client.get(f"{url}/overview", headers=org.headers).json()
    assert o["latest_run"] is None and o["features_without_scenarios"] == 0
    assert client.get(f"{url}/activity", headers=org.headers).json()[0]["action"] == "project.created"
    assert client.delete(url, headers=org.headers).status_code == 204
    assert client.get(url, headers=org.headers).status_code == 404


def test_environment_defaults_and_private_addresses(client, make_org):
    org = make_org()
    url = f"/api/v1/projects/{org.project_id}/environments"
    r = client.post(url, json={"name": "qa", "base_url": "https://qa.example.com:8443/app/"}, headers=org.headers)
    assert r.status_code == 201, r.text
    assert r.json()["allowed_hosts"] == ["qa.example.com:8443"] and r.json()["state"] == "not_connected"
    r = client.post(url, json={"name": "dev", "base_url": "http://localhost:3000"}, headers=org.headers)
    assert r.status_code == 422 and r.json()["error"]["code"] == "private_address"
    agent = client.post("/api/v1/integrations/local-agent/register", json={"name": "laptop"}, headers=org.headers).json()
    r = client.post(url, json={"name": "dev", "base_url": "http://localhost:3000", "agent_id": agent["id"]},
                    headers=org.headers)
    assert r.status_code == 201, r.text
    assert client.patch(f"/api/v1/environments/{r.json()['id']}", json={"agent_id": None},
                        headers=org.headers).status_code == 422


def test_environment_check_queues_a_job(client, make_org):
    org = make_org()
    r = client.post(f"/api/v1/environments/{org.environment_id}/check", headers=org.headers)
    assert r.status_code == 202, r.text
    with tenant_session(org.org_id) as db:
        job = db.get(m.TestJob, r.json()["job_id"])
        assert job.operation == "connection.check" and job.environment_id == org.environment_id
        assert db.get(m.Environment, org.environment_id).state == "validating"


# ---------------------------------------------------------------- GitHub
@pytest.fixture
def github(monkeypatch):
    s = get_settings()
    for k, v in {"github_app_id": "1", "github_app_slug": "omniqa", "github_client_id": "cid",
                 "github_app_private_key": SecretStr("k"), "github_client_secret": SecretStr("cs")}.items():
        monkeypatch.setattr(s, k, v)

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/login/oauth/access_token":
            return httpx.Response(200, json={"access_token": "user-token"})
        assert request.headers["authorization"] == "Bearer user-token"
        return httpx.Response(200, json={"installations": [{"id": 42}]})

    real = httpx.Client
    monkeypatch.setattr("omniqa.modules.integrations.service.httpx.Client",
                        lambda **k: real(**k, transport=httpx.MockTransport(answer)))


def test_github_connect_checks_the_person_and_the_installation(client, make_org, github):
    org, other = make_org(), make_org()
    sign_in(client, org.user_id)
    headers = CSRF | {"X-Organization-Id": org.org_id}
    connect = client.post("/api/v1/integrations/github/connect", headers=headers).json()
    state = parse_qs(urlsplit(connect["url"]).query)["state"][0]

    def callback(installation_id="42", state=state) -> str:
        r = client.get("/api/v1/integrations/github/callback", follow_redirects=False,
                       params={"state": state, "installation_id": installation_id, "code": "c"})
        assert r.status_code == 303
        return r.headers["location"]

    assert "reason=installation_denied" in callback("43")  # somebody else's installation
    assert "reason=invalid_state" in callback(state=state[:-3] + "abc")
    sign_in(client, other.user_id)
    assert "reason=wrong_account" in callback()
    sign_in(client, org.user_id)
    assert "github=connected" in callback()
    assert "reason=invalid_state" in callback()  # the state works once
    with tenant_session(org.org_id) as db:
        assert db.scalar(select(m.Integration.external_id).where(m.Integration.state == "connected")) == "42"


def test_github_connect_says_when_it_is_not_configured(client, make_org):
    org = make_org()
    sign_in(client, org.user_id)
    r = client.post("/api/v1/integrations/github/connect", headers=CSRF | {"X-Organization-Id": org.org_id})
    assert r.status_code == 503 and r.json()["error"]["code"] == "github_not_configured"


# ---------------------------------------------------------------- usage and billing
def test_usage_counts_once_per_key(make_org):
    org = make_org()
    with tenant_session(org.org_id) as db:
        use(db, org, "browser_seconds", 10, "job1")
        use(db, org, "browser_seconds", 10, "job1")
        assert usage.used_since(db, org.org_id, usage.month_start())["browser_seconds"] == 10


def test_allowance_stops_runs_and_a_spending_cap_extends_it(make_org):
    org = make_org()
    set_plan(org, "developer")
    allowance = 20 * 3600
    args = {"organization_id": org.org_id, "project_id": org.project_id}
    with tenant_session(org.org_id) as db:
        usage.check_run_allowed(db, **args)
        use(db, org, "browser_seconds", allowance)
        with pytest.raises(LimitExceeded) as e:
            usage.check_run_allowed(db, **args)
        assert e.value.code == "budget_exhausted"
        usage.subscription(db, org.org_id).spending_cap_inr = 1039  # 40 INR above the price buys one more hour
        db.flush()
        assert usage.remaining_budget(db, **args)["browser_seconds"] == pytest.approx(3600)
        use(db, org, "browser_seconds", 3600)
        with pytest.raises(LimitExceeded):
            usage.check_run_allowed(db, **args)


def test_project_budget_is_tighter_than_the_plan(make_org):
    org = make_org()
    with tenant_session(org.org_id) as db:
        db.get(m.Project, org.project_id).budgets = {"monthly_api_requests": 100}
        use(db, org, "api_requests", 100)
        with pytest.raises(LimitExceeded):
            usage.check_run_allowed(db, organization_id=org.org_id, project_id=org.project_id)


def test_concurrent_run_and_project_limits(client, make_org):
    org = make_org()
    set_plan(org, "free")
    assert client.post("/api/v1/projects", json={"name": "two"}, headers=org.headers).status_code == 402
    with tenant_session(org.org_id) as db:
        db.add(m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id,
                         status="running"))
        db.flush()
        with pytest.raises(LimitExceeded) as e:
            usage.check_run_allowed(db, organization_id=org.org_id, project_id=org.project_id)
        assert e.value.code == "concurrent_runs"


def test_plan_changes_invoices_and_missing_payments(client, make_org, monkeypatch):
    from omniqa.modules.billing.service import generate_invoice

    org = make_org()
    post = lambda path, body=None: client.post(f"/api/v1/billing{path}", json=body, headers=org.headers)  # noqa: E731
    assert post("/plan", {"plan": "startup"}).json()["plan"] == "startup"
    assert post("/plan", {"plan": "enterprise"}).status_code == 503
    assert client.put("/api/v1/billing/spending-cap", json={"spending_cap_inr": 100}, headers=org.headers).status_code == 422
    start = usage.month_start()
    with tenant_session(org.org_id) as db:
        a = generate_invoice(db, org.org_id, start, start + timedelta(days=31))
        assert a.amount_paise == 399_900 and generate_invoice(db, org.org_id, start, start).id == a.id
        invoice_id = a.id
    r = post(f"/invoices/{invoice_id}/pay")
    assert r.status_code == 503 and r.json()["error"]["code"] == "payments_unavailable"
    monkeypatch.setattr(get_settings(), "env", "production")
    assert post("/plan", {"plan": "business"}).status_code == 503


# ---------------------------------------------------------------- notifications
def webhook(client, org, events=("run.*",)) -> dict:
    r = client.post("/api/v1/notification-targets", headers=org.headers, json={
        "kind": "webhook", "name": "hook", "events": list(events), "url": "https://hooks.example.com/secret-path"})
    assert r.status_code == 201, r.text
    return r.json()


def notify(org, event="run.failed") -> None:
    with tenant_session(org.org_id) as db:
        notifications.notify(db, organization_id=org.org_id, event=event, title="Run failed", body="2 failures",
                             url="/runs/1", data={"n": 2})


def deliveries(org) -> list[m.NotificationDelivery]:
    with tenant_session(org.org_id) as db:
        return list(db.scalars(select(m.NotificationDelivery).order_by(m.NotificationDelivery.id)))


def deliver_for(org) -> None:
    with tenant_session(org.org_id) as db:  # RLS keeps other tests' rows out
        notifications.deliver_pending(db)


def test_webhook_is_signed_and_filtered_by_event(client, make_org, monkeypatch):
    org, calls = make_org(), []
    target = webhook(client, org)
    assert "secret-path" not in client.get("/api/v1/notification-targets", headers=org.headers).text
    monkeypatch.setattr(notifications, "post", lambda url, body, headers: calls.append((url, body, headers)) or 200)
    notify(org)
    notify(org, "usage.threshold")  # not subscribed
    deliver_for(org)
    deliver_for(org)
    [(url, body, headers)] = calls
    stamp = int(headers["X-OmniQA-Signature"].split(",")[0][2:])
    assert headers["X-OmniQA-Signature"] == notifications.signature(target["signing_secret"], stamp, body)
    assert url == "https://hooks.example.com/secret-path" and deliveries(org)[0].status == "delivered"


def test_failed_delivery_waits_then_gives_up(client, make_org, monkeypatch):
    org, calls = make_org(), []
    webhook(client, org)
    monkeypatch.setattr(notifications, "post", lambda *a: calls.append(1) or 500)
    notify(org)
    deliver_for(org)
    deliver_for(org)
    assert len(calls) == 1 and deliveries(org)[0].status == "pending"  # not again before the wait is over
    for _ in range(notifications.MAX_ATTEMPTS):
        with tenant_session(org.org_id) as db:
            db.scalar(select(m.NotificationDelivery)).updated_at = m.now() - timedelta(days=1)
        deliver_for(org)
    [d] = deliveries(org)
    assert d.status == "failed" and d.attempts == notifications.MAX_ATTEMPTS and "500" in d.last_error


def test_target_rules(client, make_org):
    org = make_org()
    for body in ({"kind": "slack", "url": "https://evil.example.com/x"}, {"kind": "webhook", "url": "http://example.com"},
                 {"kind": "email", "recipients": ["stranger@example.com"]}):
        r = client.post("/api/v1/notification-targets", json={"name": "t", "events": ["*"], **body}, headers=org.headers)
        assert r.status_code == 422, body


def test_audit_log_can_be_filtered_and_exported(client, make_org):
    org = make_org()
    client.post("/api/v1/workspaces", json={"name": "=1+1"}, headers=org.headers)
    base = f"/api/v1/organizations/{org.org_id}/audit-events"
    rows = client.get(base, params={"action": "workspace."}, headers=org.headers).json()["items"]
    assert [r["action"] for r in rows] == ["workspace.created"]
    r = client.get(f"{base}/export", headers=org.headers)
    assert r.headers["content-type"].startswith("text/csv") and "workspace.created" in r.text
