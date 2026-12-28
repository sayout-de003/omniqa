"""Webhooks, forks, merges, deployments, trackers and notifications against the real database."""

import hashlib
import hmac
import json
import time
from datetime import timedelta

import pytest
import respx
from omniqa.core.errors import Forbidden
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from omniqa.modules.ci.service import publish_result
from omniqa.modules.integrations.connections import endpoint_secret, new_endpoint, seal
from omniqa.modules.issues.service import sync_issues
from omniqa.modules.jobs import service as jobs
from omniqa.modules.notifications import safe_http
from omniqa.modules.notifications import service as notifications
from omniqa.modules.summaries.service import send_reminders, send_weekly
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import DiscoverInput
from sqlalchemy import select

API = "/api/v1"
A, B = "a" * 40, "b" * 40
GL = "https://gitlab.com/api/v4/projects/acme%2Fshop"
GQL = "https://api.linear.app/graphql"


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(safe_http, "public_address", lambda host, port: host)
    monkeypatch.setattr("omniqa.adapters.rest.time.sleep", lambda _s: None)
    with respx.mock(assert_all_called=False) as mock:
        yield mock


def integration(db, org_id, kind, secret, **config):
    row = m.Integration(organization_id=org_id, kind=kind, name=kind, state="connected", config=config)
    db.add(row)
    db.flush()
    seal(row, secret)
    db.flush()
    return row


@pytest.fixture
def shop(make_org, web):
    """An organisation with a connected GitLab project."""
    o = make_org()
    with tenant_session(o.org_id) as db:
        i = integration(db, o.org_id, "gitlab", {"token": "glpat"}, base_url="https://gitlab.com", auth="token", access="write")
        repo = m.Repository(organization_id=o.org_id, project_id=o.project_id, integration_id=i.id, provider="gitlab",
                            full_name="acme/shop", default_branch="main", state="ready")
        db.add(repo)
        db.flush()
        hook, o.secret = new_endpoint(db, o.org_id, "gitlab", project_id=o.project_id, repository_id=repo.id, integration_id=i.id)
        o.integration_id, o.repository_id, o.hook = i.id, repo.id, hook.id
    web.route(url__startswith=GL).respond(json=[])
    return o


def finding(db, o, **kw):
    f = m.Finding(**{"organization_id": o.org_id, "project_id": o.project_id, "key": f"k{time.time_ns()}", "title": "Wrong price", "severity": "high",
                     "classification": "application_defect", "confidence": "high", "evidence_level": "observed"} | kw)
    db.add(f)
    db.flush()
    return f


def send(client, o, payload, token=None):
    from omniqa.adapters.gitlab import plain_token

    return client.post(f"{API}/hooks/{o.hook}", content=json.dumps(payload).encode(),
                       headers={"X-Gitlab-Token": token or plain_token(o.secret)})


def merge_request(action, branch="fix", source=1, sha=A, number=3, **attributes):
    return {"object_kind": "merge_request", "project": {"path_with_namespace": "acme/shop"}, "object_attributes": {
        "iid": number, "action": action, "last_commit": {"id": sha}, "source_branch": branch, "source_project_id": source,
        "target_project_id": 1} | attributes}


def run_of(o, run_id):
    with tenant_session(o.org_id) as db:
        run = db.get_one(m.TestRun, run_id)
        db.expunge(run)
        return run


def test_a_wrong_signature_changes_nothing(client, shop):
    assert send(client, shop, merge_request("open"), token="wrong").status_code == 401
    assert client.post(f"{API}/hooks/hook_none", content=b"{}").status_code == 404
    with tenant_session(shop.org_id) as db:
        assert db.scalars(select(m.TestRun)).all() == []
        assert db.get_one(m.WebhookEndpoint, shop.hook).last_received_at is None


def test_a_merge_request_starts_one_run(client, shop):
    first = send(client, shop, merge_request("open"))
    assert first.status_code == 200, first.text
    assert len(first.json()["run_ids"]) == 1
    assert send(client, shop, merge_request("open")).json() == first.json()
    run = run_of(shop, first.json()["run_ids"][0])
    assert (run.trigger, run.pull_request, run.commit_sha, run.created_by) == ("pull_request", 3, A, "gitlab")
    assert not run.config["approval_reasons"] and not run.config.get("untrusted")


def test_an_event_of_another_repository_is_ignored(client, shop):
    other = merge_request("open") | {"project": {"path_with_namespace": "evil/shop"}}
    assert send(client, shop, other).json() == {"run_ids": []}


def test_a_malformed_payload_is_refused(client, shop):
    assert send(client, shop, {"object_kind": "merge_request", "project": {"path_with_namespace": "acme/shop"}}).status_code == 422


def test_a_fork_waits_for_a_person_and_gets_no_secrets(client, shop):
    first = send(client, shop, merge_request("open", source=2)).json()["run_ids"][0]
    run = run_of(shop, first)
    assert run.config["untrusted"] and run.config["skip_repository"] and "fork" in run.config["approval_reasons"][0]
    assert run.status == "queued" and run.approved_by is None
    with tenant_session(shop.org_id) as db, pytest.raises(Forbidden):
        jobs.enqueue(db, organization_id=shop.org_id, project_id=shop.project_id, run_id=first, environment_id=shop.environment_id,
                     operation=Operation.BROWSER_DISCOVER, account_roles=["admin"], idempotency_key="x",
                     input=DiscoverInput(base_url="https://shop.example.com", roles=["admin"]))
    second = send(client, shop, merge_request("update", source=2, sha=B, oldrev=A)).json()["run_ids"][0]
    assert run_of(shop, first).status == "cancelled" and run_of(shop, second).status == "queued"
    send(client, shop, merge_request("close", source=2, sha=B))
    assert run_of(shop, second).status == "cancelled"


def proposal(o, status="pr_open", branch="omniqa/fix-1"):
    with tenant_session(o.org_id) as db:
        f = finding(db, o, status="triaged")
        p = m.RepairProposal(organization_id=o.org_id, project_id=o.project_id, finding_id=f.id, repository_id=o.repository_id, base_commit=A,
                             status=status, branch=branch, pull_request_url="https://gitlab.com/acme/shop/-/merge_requests/3")
        db.add(p)
        db.flush()
        return p.id, f.id


def states(o, p, f):
    with tenant_session(o.org_id) as db:
        return db.get_one(m.RepairProposal, p).status, db.get_one(m.Finding, f).status


def test_a_merge_fixes_the_finding_and_only_a_run_verifies_it(client, shop):
    p, f = proposal(shop)
    send(client, shop, merge_request("merge", branch="omniqa/fix-1", source=2))  # the same name in a fork
    send(client, shop, merge_request("merge", branch="omniqa/fix-1", number=4))
    assert states(shop, p, f) == ("pr_open", "triaged")
    send(client, shop, merge_request("close", branch="omniqa/fix-1"))
    assert states(shop, p, f) == ("closed", "triaged")
    send(client, shop, merge_request("reopen", branch="omniqa/fix-1"))
    assert states(shop, p, f) == ("pr_open", "triaged")
    for _ in range(2):
        send(client, shop, merge_request("merge", branch="omniqa/fix-1"))
        assert states(shop, p, f) == ("merged", "fixed")
    with tenant_session(shop.org_id) as db:
        assert len(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "repair.merged")).all()) == 1


def test_revoked_access_is_recorded_and_the_run_still_starts(client, shop, web):
    web.routes.clear()
    web.route(url__startswith=GL).respond(401)
    assert len(send(client, shop, merge_request("open")).json()["run_ids"]) == 1  # without the list of changed files
    with tenant_session(shop.org_id) as db:
        assert db.get_one(m.Integration, shop.integration_id).state == "revoked_access"


def test_a_result_is_published_as_status_and_comment(client, shop, web):
    run_id = send(client, shop, merge_request("open")).json()["run_ids"][0]
    web.routes.clear()
    status = web.post(f"{GL}/statuses/{A}").respond(201, json={})
    web.get("https://gitlab.com/api/v4/user").respond(json={"id": 1})
    web.get(url__startswith=f"{GL}/merge_requests/3/notes").respond(json=[])
    note = web.post(f"{GL}/merge_requests/3/notes").respond(201, json={"id": 1})
    with tenant_session(shop.org_id) as db:
        run = db.get_one(m.TestRun, run_id)
        run.status, run.gate = "completed", {"passed": False, "rules": []}
    assert publish_result(shop.org_id, run_id)
    assert json.loads(status.calls[-1].request.content)["state"] == "failed" and note.call_count == 1
    with tenant_session(shop.org_id) as db:
        db.get_one(m.Integration, shop.integration_id).config = {"base_url": "https://gitlab.com", "auth": "token", "access": "read"}
    assert publish_result(shop.org_id, run_id) is False


def test_deployment_events_match_an_environment(client, shop):
    p = {"object_kind": "deployment", "status": "success", "deployment_id": 15, "environment": "Staging", "ref": "main",
         "project": {"path_with_namespace": "acme/shop"}, "commit_url": f"https://gitlab.com/acme/shop/-/commit/{A}"}
    [first] = send(client, shop, p).json()["run_ids"]
    assert send(client, shop, p).json()["run_ids"] == [first]
    assert send(client, shop, p | {"deployment_id": 16}).json()["run_ids"] != [first]  # deployed again
    assert send(client, shop, p | {"environment": "preview", "deployment_id": 17}).json()["run_ids"] == []
    assert run_of(shop, first).trigger == "deployment"


def deploy(client, trigger, body, secret=None, at=None, **headers):
    raw = json.dumps(body).encode()
    sign = notifications.signature(secret or trigger["secret"], int(at or time.time()), raw)
    return client.post(f"{API}/hooks/{trigger['id']}", content=raw, headers={"X-OmniQA-Signature": sign} | headers)


def test_deployment_trigger(client, shop):
    url = f"{API}/projects/{shop.project_id}/deployment-triggers"
    made = client.post(url, headers=shop.headers, json={"name": "Pipeline", "environment_id": shop.environment_id})
    assert made.status_code == 201, made.text
    trigger = made.json()
    assert "secret" not in client.get(url, headers=shop.headers).json()["items"][0]
    assert deploy(client, trigger, {}, secret="no").status_code == 401
    assert deploy(client, trigger, {}, at=time.time() - 3600).status_code == 401
    assert deploy(client, trigger, {"commit": "; rm -rf"}).status_code == 422
    first = deploy(client, trigger, {"commit": A, "version": "1.2"}, **{"X-OmniQA-Delivery": "7"}).json()["run_ids"]
    assert deploy(client, trigger, {"commit": A}, at=time.time() - 5, **{"X-OmniQA-Delivery": "7"}).json()["run_ids"] == first
    assert run_of(shop, first[0]).application_version == "1.2"
    with tenant_session(shop.org_id) as db:
        db.get_one(m.Environment, shop.environment_id).is_production = True
    [live] = deploy(client, trigger, {}, **{"X-OmniQA-Delivery": "8"}).json()["run_ids"]
    assert run_of(shop, live).config["approval_reasons"]
    assert client.delete(f"{API}/deployment-triggers/{trigger['id']}", headers=shop.headers).status_code == 204
    assert deploy(client, trigger, {}).status_code == 404


# ---------------------------------------------------------------- issue trackers
class FakeLinear:
    """Answers like Linear's API for one issue."""

    def __init__(self, web):
        self.type, self.created, self.moves = "unstarted", 0, []
        web.post(GQL).mock(side_effect=self.answer)

    def answer(self, request):
        body = json.loads(request.content)
        q = body["query"]
        raw = {"id": "issue-1", "identifier": "SHO-1", "url": "https://linear.app/acme/issue/SHO-1", "state": {"name": self.type, "type": self.type}}
        if "teams(" in q:
            data = {"teams": {"nodes": [{"id": "team", "key": "SHO", "name": "Shop"}]}}
        elif "webhookCreate" in q:
            data = {"webhookCreate": {"webhook": {"id": "wh"}}}
        elif "issueCreate" in q:
            self.created += 1
            data = {"issueCreate": {"issue": raw}}
        elif "states" in q:
            data = {"issue": {"team": {"states": {"nodes": [{"id": "completed", "type": "completed", "position": 2},
                                                           {"id": "unstarted", "type": "unstarted", "position": 1}]}}}}
        elif "issueUpdate" in q:
            self.type = body["variables"]["input"]["stateId"]
            self.moves.append(self.type)
            data = {"issueUpdate": {"issue": raw | {"state": {"name": self.type, "type": self.type}}}}
        elif not self.created:
            return respx.MockResponse(200, json={"errors": [{"message": "Entity not found: Issue"}]})
        else:
            data = {"issue": raw}
        return respx.MockResponse(200, json={"data": data})


@pytest.fixture
def linked(client, shop, web):
    shop.linear = FakeLinear(web)
    t = client.post(f"{API}/issue-trackers", headers=shop.headers, json={"kind": "linear", "token": "lin_api_secret"})
    assert t.status_code == 201, t.text
    shop.tracker = t.json()
    assert "lin_api" not in t.text and shop.tracker["default_project"] == "team"
    with tenant_session(shop.org_id) as db:
        shop.finding_id = finding(db, shop).id
    shop.issues = f"{API}/findings/{shop.finding_id}/issues"
    r = client.post(shop.issues, headers=shop.headers, json={"tracker_id": shop.tracker["id"]})
    assert r.status_code == 201, r.text
    assert client.post(shop.issues, headers=shop.headers, json={"tracker_id": shop.tracker["id"]}).json()["id"] == r.json()["id"]
    assert shop.linear.created == 1
    return shop


def linear_hook(client, o, age=0):
    with tenant_session(o.org_id) as db:
        row = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.kind == "linear"))
        secret, id_ = endpoint_secret(row), row.id
    body = json.dumps({"type": "Issue", "action": "update", "data": {"id": "issue-1"}, "webhookTimestamp": int((time.time() - age) * 1000)}).encode()
    return client.post(f"{API}/hooks/{id_}", content=body,
                       headers={"Linear-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()})


def status(o, value=None):
    with tenant_session(o.org_id) as db:
        f = db.get_one(m.Finding, o.finding_id)
        if value:
            f.status = value
        return f.status


def test_status_goes_both_ways_and_settles(client, linked):
    linked.linear.type = "completed"
    assert linear_hook(client, linked, age=3600).status_code == 401
    assert linear_hook(client, linked).status_code == 200
    sync_issues()
    assert status(linked) == "fixed" and linked.linear.moves == []
    assert sync_issues() == 0
    status(linked, "open")  # a later run still sees it
    sync_issues()
    assert linked.linear.moves == ["unstarted"]
    status(linked, "verified_fixed")
    sync_issues()
    assert linked.linear.moves == ["unstarted", "completed"]
    linear_hook(client, linked)  # the echo of our own change
    sync_issues()
    assert status(linked) == "verified_fixed" and len(linked.linear.moves) == 2 and sync_issues() == 0


def test_a_refused_key_stops_the_sync(client, linked, web):
    web.post(GQL).respond(401)
    status(linked, "verified_fixed")
    sync_issues()
    assert client.get(f"{API}/issue-trackers", headers=linked.headers).json()["items"][0]["state"] == "revoked_access"
    assert client.get(linked.issues, headers=linked.headers).json()["items"][0]["last_error"]
    assert sync_issues() == 0


# ---------------------------------------------------------------- notifications
def test_reminders_and_the_summary_are_sent_once_a_week(client, make_org, monkeypatch):
    o = make_org()
    mails = []
    monkeypatch.setattr(notifications, "email_configured", lambda: True)
    monkeypatch.setattr(notifications, "send_email", lambda to, subject, text: mails.append((to, subject, text)))
    with tenant_session(o.org_id) as db:
        db.add(m.Integration(organization_id=o.org_id, kind="email", name="Mail", state="connected",
                             config={"events": ["finding.reminder", "quality.weekly"], "recipients": ["lead@example.com"]}))
        finding(db, o, assignee_id=o.user_id)
        finding(db, o)
    with system_session() as db:
        person = db.get_one(m.User, o.user_id).email
    later = m.now() + timedelta(days=2)
    for _ in range(2):
        send_reminders(later)
        send_weekly()
    for _ in range(20):
        with system_session() as db:
            if notifications.deliver_pending(db, limit=1) is None:
                break
    mine = [x for x in mails if x[0] in (person, "lead@example.com")]
    assert sorted(x[0] for x in mine) == sorted([person, "lead@example.com"])
    assert "1 open finding is assigned" in next(x[1] for x in mine if x[0] == person)
    r = client.get(f"{API}/quality-summary/weekly", headers=o.headers, params={"day": m.now().date().isoformat()})
    assert r.status_code == 200, r.text
    assert r.json()["projects"][0]["open_findings"] == {"high": 2}


@pytest.mark.parametrize(("url", "ok"), [
    ("https://prod-1.westeurope.logic.azure.com/workflows/x?sig=s", True),
    ("https://default1.2.environment.api.powerplatform.com/powerautomate/x?sig=s", True),
    ("https://acme.webhook.office.com/webhookb2/x", False), ("https://hooks.example.com/x", False)])
def test_teams_accepts_only_workflows(client, make_org, monkeypatch, url, ok):
    monkeypatch.setattr(safe_http, "public_address", lambda host, port: host)
    o = make_org()
    r = client.post(f"{API}/notification-targets", headers=o.headers, json={"kind": "teams", "name": "T", "url": url, "events": ["*"]})
    assert (r.status_code < 300) is ok, r.text
    assert "sig=s" not in r.text
