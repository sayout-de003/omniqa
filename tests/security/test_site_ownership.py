"""A site that nobody proved to own can only be looked at."""

import pytest
from omniqa.core.config import get_settings
from omniqa.core.errors import Conflict, Forbidden
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.environments import ownership
from omniqa.modules.jobs.service import effective_permissions, enqueue
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import ConnectionCheckInput

API = "/api/v1"


@pytest.fixture(autouse=True)
def strict(database, monkeypatch):
    monkeypatch.setattr(get_settings(), "require_site_proof", True)


def policy(o, key="k"):
    with tenant_session(o.org_id) as db:
        job = enqueue(db, organization_id=o.org_id, project_id=o.project_id, run_id=None, environment_id=o.environment_id,
                      operation=Operation.CONNECTION_CHECK, input=ConnectionCheckInput(base_url="https://shop.example.com"),
                      idempotency_key=f"{o.project_id}:{key}")
        return job.payload["policy"]


def change(o, **values):
    with tenant_session(o.org_id) as db:
        env = db.get(m.Environment, o.environment_id)
        for k, v in values.items():
            setattr(env, k, v)


def test_an_unproven_site_is_only_looked_at(client, make_org, monkeypatch):
    o = make_org()
    change(o, allow_destructive=True, allow_security_active=True)
    before = policy(o, "before")
    assert (before["autonomy"], before["allow_destructive"], before["allow_security_active"]) == ("observe", False, False)
    with tenant_session(o.org_id) as db:
        env = db.get(m.Environment, o.environment_id)
        assert effective_permissions(env, None) == (False, False)
        with pytest.raises(Forbidden):
            ownership.need(env, "Load tests")
    url = f"{API}/environments/{o.environment_id}/ownership"
    assert client.get(url, headers=o.headers).json()["proven"] is False
    shown = client.post(url, headers=o.headers).json()
    assert shown["value"].startswith("omniqa-verification=") and shown["file_url"].startswith("https://shop.example.com/.well-known/")
    assert client.post(url, headers=o.headers).json()["value"] == shown["value"]

    asked = []
    monkeypatch.setattr(ownership, "look", lambda host, wanted: asked.append((host, wanted)) or "file")
    assert client.post(f"{url}/verify", headers=o.headers).json()["proven"] is True
    assert asked == [("shop.example.com", shown["value"])]
    after = policy(o, "after")
    assert (after["autonomy"], after["allow_destructive"], after["allow_security_active"]) == ("test", True, True)


def test_a_failed_check_changes_nothing(client, make_org, monkeypatch):
    def nothing(host, wanted):
        raise Conflict("no", code="site_not_proven")

    monkeypatch.setattr(ownership, "look", nothing)
    o = make_org()
    r = client.post(f"{API}/environments/{o.environment_id}/ownership/verify", headers=o.headers)
    assert r.status_code == 409 and policy(o)["autonomy"] == "observe"


@pytest.mark.parametrize(("method", "host", "covered"), [
    ("file", "shop.example.com", True), ("file", "example.com", False), ("dns", "example.com", True),
    ("dns", "other.example.com", False), ("dns", "ple.com", False)])
def test_what_a_proof_covers(make_org, method, host, covered):
    o = make_org()
    with tenant_session(o.org_id) as db:
        db.add(m.SiteProof(organization_id=o.org_id, host=host, challenge="c", method=method, verified_at=m.now()))
    assert policy(o)["autonomy"] == ("test" if covered else "observe")


def test_a_proof_belongs_to_one_organization(client, make_org):
    o, other = make_org(), make_org()
    with tenant_session(o.org_id) as db:
        db.add(m.SiteProof(organization_id=o.org_id, host="shop.example.com", challenge="c", method="file", verified_at=m.now()))
    assert policy(other)["autonomy"] == "observe"
    url = f"{API}/environments/{o.environment_id}/ownership"
    assert client.get(url, headers=other.headers).status_code == 404
    assert client.post(f"{url}/verify", headers=other.headers).status_code == 404


@pytest.mark.parametrize("address", ["http://localhost:3000", "http://192.168.1.20", "http://shop.test", "http://nas.local", ""])
def test_addresses_that_need_no_proof(make_org, address):
    o = make_org()
    change(o, base_url=address)
    assert policy(o)["autonomy"] == "test"


def test_the_address_decides_and_not_an_earlier_proof(make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        db.add(m.SiteProof(organization_id=o.org_id, host="shop.example.com", challenge="c", method="file", verified_at=m.now()))
    change(o, base_url="https://bank.example.org")
    assert policy(o)["autonomy"] == "observe"
