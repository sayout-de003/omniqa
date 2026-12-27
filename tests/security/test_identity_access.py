import pytest
from omniqa.core.crypto import new_token
from omniqa.core.ids import new_id
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from sqlalchemy import select


def add_member(org, role: str):
    """Another member of `org`: (membership id, API key headers)."""
    token, hashed = new_token("oq")
    with system_session() as db:
        user = m.User(email=f"{new_id('u')}@example.com")
        db.add(user)
        db.flush()
        role_id = db.scalar(select(m.Role.id).where(m.Role.organization_id == org.org_id, m.Role.key == role))
        member = m.Membership(organization_id=org.org_id, user_id=user.id, role_id=role_id)
        db.add_all([member, m.ApiKey(organization_id=org.org_id, name="k", token_hash=hashed, token_hint="x",
                                     scopes=sorted(DEFAULT_ROLES[role]), created_by=user.id)])
        db.flush()
        return member.id, {"Authorization": f"Bearer {token}"}


def role_id(org, key: str) -> str:
    with tenant_session(org.org_id) as db:
        return db.scalar(select(m.Role.id).where(m.Role.key == key))


def owner_membership(org) -> str:
    with tenant_session(org.org_id) as db:
        return db.scalar(select(m.Membership.id).where(m.Membership.user_id == org.user_id))


def test_other_tenants_records_answer_404(client, make_org):
    a, b = make_org(), make_org()
    with tenant_session(b.org_id) as db:
        agent = m.WorkerAgent(organization_id=b.org_id, name="b", token_hash=new_id("h"), local_paths=["/srv"])
        db.add(agent)
        db.flush()
        agent_id = agent.id
    calls = [
        ("get", f"/projects/{b.project_id}", None), ("patch", f"/projects/{b.project_id}", {"name": "x"}),
        ("delete", f"/projects/{b.project_id}", None), ("get", f"/projects/{b.project_id}/overview", None),
        ("get", f"/projects/{b.project_id}/activity", None), ("get", f"/projects/{b.project_id}/environments", None),
        ("get", f"/projects/{b.project_id}/repositories", None), ("get", f"/environments/{b.environment_id}", None),
        ("patch", f"/environments/{b.environment_id}", {"name": "x"}),
        ("post", f"/environments/{b.environment_id}/accounts", {"role": "admin", "username": "u", "password": "p"}),
        ("get", f"/organizations/{b.org_id}", None), ("get", f"/organizations/{b.org_id}/members", None),
        ("get", f"/organizations/{b.org_id}/export", None), ("get", f"/organizations/{b.org_id}/audit-events", None),
        ("delete", f"/integrations/local-agents/{agent_id}", None), ("patch", f"/workspaces/{b.workspace_id}", {"name": "x"}),
        ("get", f"/usage/projects/{b.project_id}", None),
        # The other tenant's ids inside a request body.
        ("post", "/projects", {"name": "x", "workspace_id": b.workspace_id}),
        ("patch", f"/environments/{a.environment_id}", {"agent_id": agent_id}),
        ("post", f"/projects/{a.project_id}/repositories", {"provider": "local", "full_name": "/srv/x", "agent_id": agent_id}),
        ("patch", f"/organizations/{a.org_id}/members/{owner_membership(a)}", {"role_id": role_id(b, "viewer")}),
    ]
    for method, path, body in calls:
        r = client.request(method, "/api/v1" + path, json=body, headers=a.headers)
        assert r.status_code == 404, (method, path, r.status_code, r.text)
    r = client.get("/api/v1/projects", headers=a.headers | {"X-Organization-Id": b.org_id})
    assert [p["id"] for p in r.json()["items"]] == [a.project_id]


def test_an_admin_cannot_become_or_touch_an_owner(client, make_org):
    org = make_org()
    admin_id, admin = add_member(org, "admin")
    base = f"/api/v1/organizations/{org.org_id}"
    owner = role_id(org, "owner")
    attempts = [
        client.patch(f"{base}/members/{admin_id}", json={"role_id": owner}, headers=admin),
        client.post(f"{base}/members/invite", json={"email": "x@example.com", "role_id": owner}, headers=admin),
        client.delete(f"{base}/members/{owner_membership(org)}", headers=admin),
        client.patch(f"{base}/members/{owner_membership(org)}", json={"role_id": role_id(org, "viewer")}, headers=admin),
        client.post(f"{base}/roles", json={"name": "Super", "permissions": ["org:delete"]}, headers=admin),
        client.patch(f"{base}/roles/{role_id(org, 'viewer')}", json={"permissions": ["billing:manage"]}, headers=admin),
        client.patch(f"{base}/roles/{owner}", json={"permissions": []}, headers=org.headers),
        client.post("/api/v1/api-keys", json={"name": "k", "scopes": ["org:delete"]}, headers=admin),
    ]
    assert [r.status_code for r in attempts] == [403] * len(attempts), [r.text for r in attempts]


def test_the_last_owner_stays_and_a_second_one_frees_them(client, make_org):
    org = make_org()
    mine, base = owner_membership(org), f"/api/v1/organizations/{org.org_id}/members"
    viewer = {"role_id": role_id(org, "viewer")}
    for r in (client.delete(f"{base}/{mine}", headers=org.headers),
              client.patch(f"{base}/{mine}", json=viewer, headers=org.headers)):
        assert r.status_code == 409 and r.json()["error"]["code"] == "last_owner"
    add_member(org, "owner")
    assert client.patch(f"{base}/{mine}", json=viewer, headers=org.headers).status_code == 204
    # The demotion takes effect at once, for keys that were made before it too.
    assert client.get(base, headers=org.headers).status_code == 200
    assert client.post("/api/v1/workspaces", json={"name": "x"}, headers=org.headers).status_code == 403


def test_removing_a_member_ends_their_access(client, make_org):
    org = make_org()
    member_id, headers = add_member(org, "developer")
    assert client.get("/api/v1/projects", headers=headers).status_code == 200
    assert client.delete(f"/api/v1/organizations/{org.org_id}/members/{member_id}", headers=org.headers).status_code == 204
    assert client.get("/api/v1/projects", headers=headers).status_code == 401


def test_api_keys_are_limited_to_their_scopes_and_can_be_revoked(client, make_org):
    org = make_org()
    r = client.post("/api/v1/api-keys", json={"name": "ci", "scopes": ["projects:read"]}, headers=org.headers).json()
    key = {"Authorization": f"Bearer {r['token']}"}
    assert client.get("/api/v1/projects", headers=key).status_code == 200
    assert client.post("/api/v1/projects", json={"name": "x"}, headers=key).status_code == 403
    assert client.get("/api/v1/auth/me", headers=key).status_code == 403
    assert r["token"] not in client.get("/api/v1/api-keys", headers=org.headers).text
    client.delete(f"/api/v1/api-keys/{r['id']}", headers=org.headers)
    assert client.get("/api/v1/projects", headers=key).status_code == 401


def test_credentials_are_write_only_encrypted_and_audited(client, make_org):
    org = make_org()
    url = f"/api/v1/environments/{org.environment_id}/accounts"
    r = client.post(url, json={"role": "admin", "username": "root-user", "password": "s3cret-pw"}, headers=org.headers)
    assert r.status_code == 200, r.text
    texts = [r.text, client.get(url, headers=org.headers).text,
             client.get(f"/api/v1/organizations/{org.org_id}/audit-events", headers=org.headers).text,
             client.get(f"/api/v1/organizations/{org.org_id}/export", headers=org.headers).text]
    assert not any("s3cret-pw" in t or "root-user" in t for t in texts)
    from omniqa.modules.environments.service import resolve_accounts

    with tenant_session(org.org_id) as db:
        assert "s3cret-pw" not in db.scalar(select(m.TestAccount.secret))
        assert resolve_accounts(db, org.environment_id, ["admin"])[0].password == "s3cret-pw"
        db.flush()
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "credential.accessed"))


def test_login_urls_outside_the_application_are_refused(client, make_org):
    org = make_org()
    for bad in ("https://evil.example.net/login", "//evil.example.net/login"):
        r = client.post(f"/api/v1/environments/{org.environment_id}/accounts", headers=org.headers,
                        json={"role": "admin", "username": "u", "password": "p", "login": {"login_url": bad}})
        assert r.status_code == 422, bad


def test_risky_environment_settings_need_the_matching_permission(client, make_org):
    org = make_org()
    _, qa = add_member(org, "qa_engineer")
    url = f"/api/v1/environments/{org.environment_id}"
    assert client.patch(url, json={"allow_security_active": True, "authorization_confirmed": True},
                        headers=qa).status_code == 403
    r = client.patch(url, json={"allow_security_active": True}, headers=org.headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "authorization_required"
    assert client.patch(url, json={"is_production": True}, headers=qa).status_code == 200
    for change in ({"is_production": False}, {"allow_destructive": True}):
        assert client.patch(url, json=change, headers=qa).status_code == 403
    assert client.get(url, headers=qa).json()["is_production"] is True


def test_a_deleted_organization_is_closed_and_later_erased(client, make_org):
    from omniqa.modules.organizations.service import purge_deleted

    org, other = make_org(), make_org()
    url = f"/api/v1/organizations/{org.org_id}"
    assert client.request("delete", url, json={"confirm_name": "wrong"}, headers=org.headers).status_code == 422
    assert client.request("delete", url, json={"confirm_name": "Acme"}, headers=org.headers).status_code == 204
    assert client.get("/api/v1/projects", headers=org.headers).status_code == 401
    purge_deleted(grace_days=30)
    with system_session() as db:
        assert db.get(m.Organization, org.org_id)
    purge_deleted(grace_days=0)
    with system_session() as db:
        assert db.get(m.Organization, org.org_id) is None and db.get(m.Project, org.project_id) is None
        assert db.get(m.Project, other.project_id)


@pytest.mark.parametrize("role", sorted(set(DEFAULT_ROLES) - {"owner", "auditor", "admin"}))
def test_only_audit_readers_see_the_audit_log(client, make_org, role):
    org = make_org(role)
    assert client.get(f"/api/v1/organizations/{org.org_id}/audit-events", headers=org.headers).status_code == 403
