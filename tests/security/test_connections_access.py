"""Connections of one organisation are invisible and unusable to another, and need the right permission."""

import pytest
from omniqa.core.crypto import encrypt
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.integrations.connections import new_endpoint, seal, start_oauth
from pydantic import SecretStr

API = "/api/v1"


@pytest.fixture
def victim(make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        i = m.Integration(organization_id=o.org_id, kind="linear", name="Linear", state="connected", config={"sync": True})
        g = m.Integration(organization_id=o.org_id, kind="gitlab", name="GitLab", state="connected", config={"base_url": "https://gitlab.com"})
        db.add_all([i, g])
        db.flush()
        seal(i, {"token": "k"})
        seal(g, {"token": "k"})
        repo = m.Repository(organization_id=o.org_id, project_id=o.project_id, integration_id=g.id, provider="gitlab", full_name="acme/shop",
                            default_branch="main", state="ready")
        f = m.Finding(organization_id=o.org_id, project_id=o.project_id, key="k", title="T", severity="high", confidence="high",
                      classification="security_vulnerability", evidence_level="observed")
        db.add_all([repo, f])
        db.flush()
        link = m.IssueLink(organization_id=o.org_id, finding_id=f.id, integration_id=i.id, external_id="1", key="A-1", url="https://x",
                           finding_status="open")
        db.add(link)
        trigger, _ = new_endpoint(db, o.org_id, "deploy", name="T", project_id=o.project_id, environment_id=o.environment_id)
        db.flush()
        o.tracker, o.repository, o.finding, o.link, o.trigger, o.gitlab = i.id, repo.id, f.id, link.id, trigger.id, g.id
    return o


def test_other_tenants_get_404(client, make_org, victim):
    h = make_org().headers
    calls = [
        ("GET", f"/repositories/{victim.repository}/webhook", None), ("POST", f"/repositories/{victim.repository}/webhook", None),
        ("GET", f"/projects/{victim.project_id}/deployment-triggers", None), ("DELETE", f"/deployment-triggers/{victim.trigger}", None),
        ("POST", f"/projects/{victim.project_id}/deployment-triggers", {"name": "x", "environment_id": victim.environment_id}),
        ("PATCH", f"/issue-trackers/{victim.tracker}", {"sync": False}), ("DELETE", f"/issue-trackers/{victim.tracker}", None),
        ("GET", f"/issue-trackers/{victim.tracker}/projects", None), ("GET", f"/findings/{victim.finding}/issues", None),
        ("POST", f"/findings/{victim.finding}/issues", {"tracker_id": victim.tracker}), ("POST", f"/issues/{victim.link}/sync", None),
        ("DELETE", f"/issues/{victim.link}", None), ("DELETE", f"/integrations/{victim.gitlab}", None)]
    for method, path, body in calls:
        assert client.request(method, API + path, headers=h, json=body).status_code == 404, path
    assert client.get(f"{API}/issue-trackers", headers=h).json()["items"] == []


def test_ids_of_another_tenant_cannot_be_mixed_in(client, make_org, victim):
    o = make_org()
    url = f"{API}/projects/{o.project_id}/deployment-triggers"
    assert client.post(url, headers=o.headers, json={"name": "x", "environment_id": victim.environment_id}).status_code == 404
    body = {"name": "x", "environment_id": o.environment_id, "repository_id": victim.repository}
    assert client.post(url, headers=o.headers, json=body).status_code == 404


def test_a_viewer_cannot_connect_or_change(client, make_org):
    o = make_org("viewer")
    for path, body in (("/integrations/gitlab/connect", {}), ("/integrations/gitlab/token", {"token": "x" * 20}),
                       ("/issue-trackers", {"kind": "linear", "token": "x" * 20}),
                       (f"/projects/{o.project_id}/deployment-triggers", {"name": "x", "environment_id": o.environment_id})):
        assert client.post(API + path, headers=o.headers, json=body).status_code == 403, path


@pytest.mark.parametrize("url", ["https://127.0.0.1", "https://169.254.169.254", "http://gitlab.example.com", "https://localhost"])
def test_a_self_managed_address_cannot_point_inside(client, make_org, url):
    r = client.post(f"{API}/integrations/gitlab/token", headers=make_org().headers, json={"token": "x" * 20, "base_url": url})
    assert r.status_code == 422, r.text


def test_the_oauth_callback_needs_our_state_and_the_same_person(client, make_org, monkeypatch):
    from omniqa.core.config import get_settings

    monkeypatch.setattr(get_settings(), "gitlab_client_id", "id")
    monkeypatch.setattr(get_settings(), "gitlab_client_secret", SecretStr("secret"))
    o = make_org()
    with tenant_session(o.org_id) as db:
        row, url = start_oauth(db, o.org_id, o.user_id, "gitlab")
        id_ = row.id
    assert "code_challenge_method=S256" in url and "secret" not in url
    r = client.get(f"{API}/integrations/gitlab/callback", params={"code": "c", "state": "forged"}, follow_redirects=False)
    assert "gitlab=connected" not in r.headers.get("location", "")
    with tenant_session(o.org_id) as db:
        assert db.get_one(m.Integration, id_).state == "pending_authorization"


def test_a_webhook_secret_is_bound_to_its_endpoint(victim):
    from omniqa.core.crypto import decrypt

    sealed = encrypt(victim.org_id, "webhook:hook_a", "s")
    with pytest.raises(Exception):  # noqa: B017
        decrypt(victim.org_id, "webhook:hook_b", sealed)
