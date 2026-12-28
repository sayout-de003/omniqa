import pytest
from enterprise_helpers import CSRF, add_member, enterprise, role_id, role_of, sign_in
from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session
from omniqa.db import models as m
from sqlalchemy import select

SCIM = "/api/v1/scim/v2"


@pytest.fixture(autouse=True)
def no_rate_limits(monkeypatch):
    monkeypatch.setattr("omniqa.modules.scim.router.rate_limit", lambda *a, **k: None)


@pytest.fixture
def org(client, make_org):
    o = enterprise(make_org())
    sign_in(client, o.user_id)
    r = client.post(f"{o.url}/scim/tokens", headers=CSRF)
    assert r.status_code == 201, r.text
    o.scim = {"Authorization": f"Bearer {r.json()['token']}"}
    return o


def user(client, org, name="ana", **kw):
    return client.post(f"{SCIM}/Users", headers=org.scim, json={"userName": f"{name}@{org.domain}", "externalId": f"ext-{name}"} | kw)


def patch(client, org, path: str, *operations):
    return client.patch(f"{SCIM}{path}", headers=org.scim, json={"Operations": list(operations)})


def test_users_are_created_found_and_updated(client, org):
    r = user(client, org, name="Ana", displayName="Ana")
    assert r.status_code == 201 and r.headers["content-type"].startswith("application/scim+json"), r.text
    id_, email = r.json()["id"], f"ana@{org.domain}"
    assert role_of(org, email) == "viewer"
    found = client.get(f"{SCIM}/Users", headers=org.scim, params={"filter": f'userName eq "ANA@{org.domain}"'}).json()
    assert found["totalResults"] == 1 and found["Resources"][0]["id"] == id_
    assert client.get(f"{SCIM}/Users", headers=org.scim, params={"filter": 'userName eq "x"'}).json()["Resources"] == []
    r = client.get(f"{SCIM}/Users", headers=org.scim, params={"filter": "active eq true"})
    assert r.status_code == 400 and r.json()["scimType"] == "invalidFilter"
    assert user(client, org).status_code == 409
    r = patch(client, org, f"/Users/{id_}", {"op": "Replace", "path": "displayName", "value": "Ana B"})
    assert r.json()["displayName"] == "Ana B"
    assert client.get(f"{SCIM}/Users/none", headers=org.scim).json()["status"] == "404"


@pytest.mark.parametrize("operation", [{"op": "Replace", "path": "active", "value": "False"},
                                       {"op": "replace", "value": {"active": False}}])
def test_deactivation_ends_sessions_and_keys_at_once(client, org, operation):
    id_, email = user(client, org).json()["id"], f"ana@{org.domain}"
    with system_session() as db:
        account = db.scalar(select(m.User).where(m.User.email == email))
        key = m.ApiKey(organization_id=org.org_id, name="k", token_hash=new_id("h"), token_hint="x", scopes=[], created_by=account.id)
        db.add(key)
    sign_in(client, account.id, sso_org_id=org.org_id)
    assert client.get("/api/v1/auth/me").status_code == 200
    assert patch(client, org, f"/Users/{id_}", operation).json()["active"] is False
    assert client.get("/api/v1/auth/me").status_code == 401
    assert role_of(org, email) is None
    with system_session() as db:
        assert db.get(m.ApiKey, key.id).revoked_at
    assert patch(client, org, f"/Users/{id_}", {"op": "replace", "path": "active", "value": True}).json()["active"] is True
    assert role_of(org, email) == "viewer"
    assert client.delete(f"{SCIM}/Users/{id_}", headers=org.scim).status_code == 204
    assert role_of(org, email) is None


def test_a_token_reaches_only_its_own_organization_and_domains(client, org, make_org):
    other = enterprise(make_org())
    id_ = user(client, org).json()["id"]
    sign_in(client, other.user_id)
    theirs = {"Authorization": f"Bearer {client.post(f'{other.url}/scim/tokens', headers=CSRF).json()['token']}"}
    for method in ("GET", "DELETE"):
        assert client.request(method, f"{SCIM}/Users/{id_}", headers=theirs).status_code == 404
    group = client.post(f"{SCIM}/Groups", headers=theirs, json={"displayName": "g", "members": [{"value": id_}]})
    assert group.status_code == 400
    assert client.post(f"{SCIM}/Users", headers=theirs, json={"userName": f"boss@{org.domain}"}).status_code == 403
    client.cookies.clear()
    assert client.get("/api/v1/projects", headers=org.scim).status_code == 401  # not an API key
    assert client.get(f"{SCIM}/Users", headers=org.headers).status_code == 401  # and the other way round


def test_a_revoked_token_stops(client, org):
    token = client.get(f"{org.url}/scim").json()["tokens"][0]["id"]
    assert client.delete(f"{org.url}/scim/tokens/{token}", headers=CSRF).status_code == 204
    r = client.get(f"{SCIM}/Users", headers=org.scim)
    assert r.status_code == 401 and r.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]


def test_groups_give_the_role_that_a_person_chose_but_never_owner(client, org):
    ana, bob = (user(client, org, name=n).json()["id"] for n in ("ana", "bob"))
    group = client.post(f"{SCIM}/Groups", headers=org.scim, json={"displayName": "owner", "members": [{"value": ana}]}).json()
    assert role_of(org, f"ana@{org.domain}") == "viewer"  # the name of a group means nothing
    url = f"{org.url}/scim/groups/{group['id']}/role"
    assert client.put(url, json={"role_id": role_id(org, "owner")}, headers=CSRF).json()["error"]["code"] == "owner_role"
    assert client.put(url, json={"role_id": role_id(org, "admin")}, headers=CSRF).status_code == 200
    assert role_of(org, f"ana@{org.domain}") == "admin"
    patch(client, org, f"/Groups/{group['id']}", {"op": "Add", "path": "members", "value": [{"value": bob}]},
          {"op": "Remove", "path": f'members[value eq "{ana}"]'})
    assert (role_of(org, f"ana@{org.domain}"), role_of(org, f"bob@{org.domain}")) == ("viewer", "admin")
    slim = client.get(f"{SCIM}/Groups", headers=org.scim, params={"excludedAttributes": "members"}).json()["Resources"][0]
    assert "members" not in slim
    assert client.delete(f"{SCIM}/Groups/{group['id']}", headers=org.scim).status_code == 204
    assert role_of(org, f"bob@{org.domain}") == "viewer"


def test_the_last_owner_survives_and_owners_keep_their_role(client, org):
    email = f"chief@{org.domain}"
    add_member(org, email, "owner")
    id_ = user(client, org, name="chief").json()["id"]
    group = client.post(f"{SCIM}/Groups", headers=org.scim, json={"displayName": "g", "members": [{"value": id_}]}).json()
    client.put(f"{org.url}/scim/groups/{group['id']}/role", json={"role_id": role_id(org, "viewer")}, headers=CSRF)
    assert role_of(org, email) == "owner"
    with system_session() as db:
        db.delete(db.scalar(select(m.Membership).where(m.Membership.organization_id == org.org_id, m.Membership.user_id == org.user_id)))
    assert patch(client, org, f"/Users/{id_}", {"op": "replace", "path": "active", "value": False}).status_code == 409
    assert client.delete(f"{SCIM}/Users/{id_}", headers=org.scim).status_code == 409
    assert role_of(org, email) == "owner"


def test_discovery_documents(client, org):
    for path in ("ServiceProviderConfig", "ResourceTypes", "Schemas"):
        assert client.get(f"{SCIM}/{path}", headers=org.scim).status_code == 200
