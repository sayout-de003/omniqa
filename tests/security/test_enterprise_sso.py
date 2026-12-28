"""Single sign-on against a stand-in provider. Most tests are about what a provider must not be able to do."""

import json
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from enterprise_helpers import CSRF, DASHBOARD, add_member, enterprise, role_id, role_of, sign_in
from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session
from omniqa.db import models as m
from omniqa.modules.sso import service
from saml_idp import assertion, encode, key_and_cert, response, sign
from sqlalchemy import func, select

KEY = rsa.generate_private_key(65537, 2048)


@pytest.fixture(autouse=True)
def no_rate_limits(monkeypatch):
    monkeypatch.setattr("omniqa.modules.sso.router.rate_limit", lambda *a, **k: None)


@pytest.fixture
def idp(monkeypatch):
    """Answers like an OpenID provider. Tests change `claims` to misbehave."""
    class Provider:
        issuer = f"https://{new_id('idp').replace('_', '-')}.example"
        claims: dict = {}
        params: dict = {}

        def answer(self, method, url, **kw):
            path = urlsplit(url).path
            if path.endswith("openid-configuration"):
                body = {"issuer": self.issuer, "authorization_endpoint": f"{self.issuer}/a", "token_endpoint": f"{self.issuer}/t",
                        "jwks_uri": f"{self.issuer}/k"}
            elif path == "/k":
                body = {"keys": [json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())) | {"kid": "k", "use": "sig"}]}
            else:
                assert path == "/t" and kw["data"]["code_verifier"] and kw["headers"]["Authorization"].startswith("Basic ")
                t = int(time.time())
                claims = {"iss": self.issuer, "aud": "client", "iat": t, "exp": t + 60, "auth_time": t, "sub": "s1",
                          "nonce": self.params["nonce"], "email_verified": True} | self.claims
                body = {"id_token": jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k"})}
            return httpx.Response(200, json=body)

    p = Provider()
    monkeypatch.setattr("omniqa.modules.sso.oidc.request", p.answer)
    return p


def connect(client, org, idp, *, enabled=True, **kw) -> str:
    sign_in(client, org.user_id)
    r = client.post(f"{org.url}/sso/connections", headers=CSRF, json={
        "name": "IdP", "default_role_id": role_id(org, "viewer"),
        "oidc": {"issuer": idp.issuer, "client_id": "client", "client_secret": "hidden-secret"}} | kw)
    assert r.status_code == 201 and "hidden-secret" not in r.text, r.text
    if enabled:
        with system_session() as db:
            row = db.get(m.SsoConnection, r.json()["id"])
            row.tested_at, row.enabled = m.now(), True
    return r.json()["id"]


def begin(client, idp, **body) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/auth/sso/start", json=body)
    assert r.status_code == 200, r.text
    idp.params = {k: v[0] for k, v in parse_qs(urlsplit(r.json()["redirect_url"]).query).items()}
    return idp.params["state"]


def callback(client, connection: str, state: str, **kw):
    return client.get(f"/api/v1/auth/sso/oidc/{connection}/callback", params={"state": state, "code": "c"} | kw, follow_redirects=False)


def login(client, org, idp, connection: str, **claims):
    idp.claims = claims
    state = begin(client, idp, email=f"x@{org.domain}", redirect_to="/projects")
    return callback(client, connection, state)


def error(r) -> str | None:
    assert r.status_code == 303
    return parse_qs(urlsplit(r.headers["location"]).query).get("sso_error", [None])[0]


def test_first_sign_in_creates_a_member_whose_session_opens_only_this_organization(client, make_org, idp):
    org, other = enterprise(make_org()), make_org()
    c, email = connect(client, org, idp), f"new@{org.domain}"
    r = login(client, org, idp, c, email=email, name="New Person")
    assert r.headers["location"] == f"{DASHBOARD}/projects", r.headers["location"]
    assert role_of(org, email) == "viewer"
    add_member(other, email, "admin")
    me = client.get("/api/v1/auth/me").json()
    assert [o["id"] for o in me["organizations"]] == [org.org_id]
    assert client.get("/api/v1/projects", headers={"X-Organization-Id": org.org_id}).status_code == 200
    assert client.get("/api/v1/projects", headers={"X-Organization-Id": other.org_id}).status_code == 404
    # The provider must not reach the account itself either.
    assert client.post("/api/v1/auth/mfa/totp", headers=CSRF).status_code == 403
    assert client.post("/api/v1/organizations", json={"name": "Mine"}, headers=CSRF).status_code == 403


def test_a_provider_cannot_speak_for_a_domain_its_organization_does_not_hold(client, make_org, idp):
    org, victim = enterprise(make_org()), enterprise(make_org())
    c = connect(client, org, idp)
    add_member(victim, f"boss@{victim.domain}", "admin")
    assert error(login(client, org, idp, c, email=f"boss@{victim.domain}")) == "domain_not_verified"
    assert error(login(client, org, idp, c, email=f"boss@{org.domain}", email_verified=False)) == "email_not_verified"
    assert error(login(client, org, idp, c)) == "no_email"
    assert "omniqa_session" not in client.cookies
    # Nor can it take the domain while the other organisation still proves that it owns it.
    sign_in(client, org.user_id)
    row = client.post(f"{org.url}/domains", json={"domain": victim.domain}, headers=CSRF).json()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "_txt_records", lambda _d: {row["txt_value"], "omniqa-verification=c"})
        r = client.post(f"{org.url}/domains/{row['id']}/verify", headers=CSRF)
        assert r.status_code == 409 and r.json()["error"]["code"] == "domain_taken"
        patch.setattr(service, "_txt_records", lambda _d: set())
        assert client.post(f"{org.url}/domains/{row['id']}/verify", headers=CSRF).json()["error"]["code"] == "domain_not_verified"


def test_an_unconfirmed_account_loses_its_password_when_the_domain_owner_vouches(client, make_org, idp):
    org, email = enterprise(make_org()), None
    c, email = connect(client, org, idp), f"early@{org.domain}"
    with system_session() as db:
        db.add(m.User(email=email, name="Squatter", password_hash="hash"))
    assert error(login(client, org, idp, c, email=email)) is None
    with system_session() as db:
        user = db.scalar(select(m.User).where(m.User.email == email))
        assert user.password_hash is None and user.email_verified_at


def test_another_subject_with_the_same_email_is_not_the_same_person(client, make_org, idp):
    org = enterprise(make_org())
    c, email = connect(client, org, idp), f"ana@{org.domain}"
    assert error(login(client, org, idp, c, email=email, sub="one")) is None
    assert error(login(client, org, idp, c, email=email, sub="two")) == "identity_conflict"
    # The known subject stays the same person, whatever email the provider now claims.
    assert error(login(client, org, idp, c, email=f"boss@{org.domain}", sub="one")) is None
    assert client.get("/api/v1/auth/me").json()["user"]["email"] == email


def test_removed_people_stay_out_and_uninvited_ones_without_jit(client, make_org, idp):
    org = enterprise(make_org())
    c, email = connect(client, org, idp), f"ana@{org.domain}"
    login(client, org, idp, c, email=email)
    with system_session() as db:
        user = db.scalar(select(m.User).where(m.User.email == email))
        db.delete(db.scalar(select(m.Membership).where(m.Membership.user_id == user.id)))
    assert error(login(client, org, idp, c, email=email)) == "removed"
    with system_session() as db:
        db.get(m.SsoConnection, c).jit = False
    assert error(login(client, org, idp, c, email=f"bob@{org.domain}", sub="s2")) == "not_a_member"


def test_state_is_bound_to_browser_and_connection_and_works_once(client, make_org, idp):
    org, other = enterprise(make_org()), enterprise(make_org())
    c, c2 = connect(client, org, idp), connect(client, other, idp)
    idp.claims = {"email": f"ana@{org.domain}"}
    assert error(callback(client, c2, begin(client, idp, email=f"x@{org.domain}"))) == "expired"
    state = begin(client, idp, email=f"x@{org.domain}")
    cookie = client.cookies.get("omniqa_sso")
    client.cookies.clear()
    assert error(callback(client, c, state)) == "wrong_browser"  # login CSRF
    client.cookies.set("omniqa_sso", cookie)
    assert error(callback(client, c, state, iss="https://evil.example")) == "invalid_response"
    client.cookies.set("omniqa_sso", cookie)
    assert error(callback(client, c, state)) == "expired"
    assert error(callback(client, c, "unknown")) == "expired"
    idp.claims = {"email": f"ana@{org.domain}", "nonce": "other"}
    assert error(callback(client, c, begin(client, idp, email=f"x@{org.domain}"))) == "invalid_response"


def test_reauthentication_must_be_recent(client, make_org, idp):
    org = enterprise(make_org())
    c = connect(client, org, idp)
    for age, expected in ((3600, "not_fresh"), (0, None)):
        idp.claims = {"email": f"ana@{org.domain}", "auth_time": int(time.time()) - age}
        assert error(callback(client, c, begin(client, idp, email=f"x@{org.domain}", reauthenticate=True))) == expected


def test_a_connection_needs_a_test_and_belongs_to_owners(client, make_org, idp):
    org = enterprise(make_org())
    c = connect(client, org, idp, enabled=False)
    url = f"{org.url}/sso/connections/{c}"
    assert client.patch(url, json={"enabled": True}, headers=CSRF).json()["error"]["code"] == "not_tested"
    r = client.post(f"{url}/test", headers=CSRF)
    state = parse_qs(urlsplit(r.json()["redirect_url"]).query)["state"][0]
    failed = client.get(f"/api/v1/auth/sso/oidc/{c}/callback", params={"state": state, "error": "access_denied"}, follow_redirects=False)
    assert failed.headers["location"].endswith(f"/settings/organization?sso_test=failed&connection={c}")
    r = client.post(f"{url}/test", headers=CSRF)
    idp.params = {k: v[0] for k, v in parse_qs(urlsplit(r.json()["redirect_url"]).query).items()}
    idp.claims = {"email": f"ana@{org.domain}"}
    assert "sso_test=ok" in callback(client, c, idp.params["state"]).headers["location"]
    assert role_of(org, f"ana@{org.domain}") is None  # a test signs nobody in
    assert client.patch(url, json={"enabled": True}, headers=CSRF).json()["enabled"] is True
    owner = client.post(f"{org.url}/sso/connections", headers=CSRF, json={
        "name": "x", "default_role_id": role_id(org, "owner"), "oidc": {"issuer": idp.issuer, "client_id": "c", "client_secret": "s"}})
    assert owner.json()["error"]["code"] == "owner_role"
    # API keys, and admins who are not owners, cannot decide who gets in.
    assert client.post(f"{org.url}/domains", json={"domain": "a.example"}, headers=org.headers).status_code in (400, 403)
    client.cookies.clear()
    assert client.post(f"{org.url}/domains", json={"domain": "a.example"}, headers=org.headers).status_code == 403
    sign_in(client, add_member(org, f"admin@{org.domain}", "admin"))
    assert client.post(f"{org.url}/domains", json={"domain": "a.example"}, headers=CSRF).status_code == 403


def test_secret_and_flow_values_are_encrypted(client, make_org, idp):
    org = enterprise(make_org())
    c = connect(client, org, idp)
    begin(client, idp, email=f"x@{org.domain}")
    with system_session() as db:
        assert db.get(m.SsoConnection, c).secret.startswith("v2:")
        flow = db.scalar(select(m.SsoFlow).where(m.SsoFlow.connection_id == c))
        assert idp.params["nonce"] not in flow.secret and flow.state_hash != idp.params["state"]


# ---------------------------------------------------------------- SAML, through the whole flow
def saml_connection(client, org, idp) -> tuple[str, str]:
    issuer = f"https://{new_id('saml').replace('_', '-')}.example"
    c = connect(client, org, idp, oidc=None, saml={"entity_id": issuer, "sso_url": f"{issuer}/sso", "certificates": [key_and_cert()[1]]})
    return c, issuer


def saml_answer(connection: str, issuer: str, email: str) -> str:
    sp = service.saml_sp(connection)
    with system_session() as db:
        request = db.scalar(select(m.SsoFlow.request_id).where(m.SsoFlow.connection_id == connection).order_by(m.SsoFlow.id.desc()).limit(1))
    inner = assertion(issuer=issuer, audience=sp.entity_id, acs=sp.acs_url, request_id=request, email=email)
    return encode(sign(response(inner, issuer=issuer, acs=sp.acs_url, request_id=request), key_and_cert()[0]))


def post_acs(client, connection: str, answer: str, state: str):
    """As a browser does it: a POST from another site brings no Lax cookies."""
    saved = dict(client.cookies)
    client.cookies.clear()
    r = client.post(f"/api/v1/auth/sso/saml/{connection}/acs", data={"SAMLResponse": answer, "RelayState": state}, follow_redirects=False)
    for k, v in saved.items():
        client.cookies.set(k, v)
    return r


def test_saml_sign_in_works_once_and_only_in_the_browser_that_started_it(client, make_org, idp):
    org = enterprise(make_org())
    c, issuer = saml_connection(client, org, idp)
    client.cookies.clear()
    url = client.post("/api/v1/auth/sso/start", json={"email": f"ana@{org.domain}"}).json()["redirect_url"]
    state = parse_qs(urlsplit(url).query)["RelayState"][0]
    answer = saml_answer(c, issuer, f"ana@{org.domain}")
    r = post_acs(client, c, answer, state)
    assert r.status_code == 303 and "/auth/sso/complete?" in r.headers["location"], r.headers["location"]
    assert error(post_acs(client, c, answer, state)) == "expired"  # replay
    complete = f"/api/v1/auth/sso/complete?state={state}"
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert error(client.get(complete, follow_redirects=False)) == "wrong_browser"
    for k, v in cookies.items():
        client.cookies.set(k, v)
    assert error(client.get(complete, follow_redirects=False)) is None
    assert client.get("/api/v1/auth/me").json()["user"]["email"] == f"ana@{org.domain}"
    with system_session() as db:
        assert db.scalar(select(func.count()).select_from(m.SsoFlow).where(
            m.SsoFlow.connection_id == c, m.SsoFlow.claims.is_not(None))) == 0


def test_a_saml_answer_for_one_organization_is_worthless_in_another(client, make_org, idp):
    org, other = enterprise(make_org()), enterprise(make_org())
    (c, issuer), (c2, _) = saml_connection(client, org, idp), saml_connection(client, other, idp)
    client.cookies.clear()
    url = client.post("/api/v1/auth/sso/start", json={"email": f"x@{org.domain}"}).json()["redirect_url"]
    state = parse_qs(urlsplit(url).query)["RelayState"][0]
    answer = saml_answer(c, issuer, f"x@{org.domain}")
    client.cookies.clear()
    url2 = client.post("/api/v1/auth/sso/start", json={"email": f"x@{other.domain}"}).json()["redirect_url"]
    assert error(post_acs(client, c2, answer, parse_qs(urlsplit(url2).query)["RelayState"][0])) == "invalid_response"
    assert error(post_acs(client, c2, answer, state)) == "expired"
