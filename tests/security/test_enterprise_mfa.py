"""Second factors, step-up, and the rules an organisation sets."""

import hashlib
import json
import time

import cbor2
import pyotp
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from enterprise_helpers import CSRF, add_member, enterprise, role_id, sign_in
from omniqa.core.config import get_settings
from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session, tenant_session
from omniqa.db import models as m
from omniqa.modules.auth.service import register
from sqlalchemy import select, update
from webauthn.helpers import bytes_to_base64url as b64

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def no_rate_limits(monkeypatch):
    monkeypatch.setattr("omniqa.modules.auth.service.rate_limit", lambda *a, **k: None)


@pytest.fixture
def person(client):
    """Someone with a password, signed in."""
    email = f"{new_id('p')}@example.com"
    with system_session() as db:
        user_id = register(db, email, PASSWORD, "Pat").id
    assert login(client, email).status_code == 200
    return user_id, email


def login(client, email):
    client.cookies.clear()
    return client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})


def code_error(r) -> str:
    return r.json()["error"]["code"]


def post(client, path, body=None):
    return client.post(f"/api/v1/auth{path}", json=body, headers=CSRF)


def enroll(client) -> tuple[str, list[str]]:
    secret = post(client, "/mfa/totp").json()["secret"]
    r = post(client, "/mfa/totp/confirm", {"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200, r.text
    return secret, r.json()["recovery_codes"]


def next_code(secret: str) -> str:
    return pyotp.TOTP(secret).at(time.time() + 30)  # the current one was used to enroll


def test_login_needs_the_second_factor_and_every_code_works_once(client, person):
    _, email = person
    secret, codes = enroll(client)
    assert len(codes) == 10
    r = login(client, email)
    assert r.status_code == 202 and r.json()["mfa_required"] and "omniqa_session" not in client.cookies
    assert client.get("/api/v1/auth/me").status_code == 401
    challenge = r.json()["challenge"]
    assert code_error(post(client, "/mfa/verify", {"challenge": challenge, "code": "000000"})) == "invalid_code"
    code = next_code(secret)
    assert post(client, "/mfa/verify", {"challenge": challenge, "code": code}).status_code == 200
    assert client.get("/api/v1/auth/me").json()["session"]["mfa"] is True
    assert post(client, "/mfa/verify", {"challenge": challenge, "code": codes[0]}).status_code == 401  # challenge is used
    challenge = login(client, email).json()["challenge"]
    assert post(client, "/mfa/verify", {"challenge": challenge, "code": code}).status_code == 422  # replayed code
    assert post(client, "/mfa/verify", {"challenge": challenge, "code": codes[0].upper()}).status_code == 200
    challenge = login(client, email).json()["challenge"]
    assert post(client, "/mfa/verify", {"challenge": challenge, "code": codes[0]}).status_code == 422
    with system_session() as db:
        stored = db.scalars(select(m.RecoveryCode.code_hash)).all()
        assert not set(codes) & set(stored)


def test_five_wrong_codes_lock_even_the_right_one(client, person):
    _, email = person
    secret, codes = enroll(client)
    challenge = login(client, email).json()["challenge"]
    for _ in range(5):
        post(client, "/mfa/verify", {"challenge": challenge, "code": "000000"})
    for code in (next_code(secret), codes[0]):
        assert post(client, "/mfa/verify", {"challenge": challenge, "code": code}).status_code == 429


def test_another_persons_factor_does_not_open_the_challenge(client, person, make_org):
    _, email = person
    enroll(client)
    challenge = login(client, email).json()["challenge"]
    sign_in(client, make_org().user_id)
    secret, codes = enroll(client)
    for code in (next_code(secret), codes[0]):
        assert post(client, "/mfa/verify", {"challenge": challenge, "code": code}).status_code == 422


def test_sensitive_actions_need_a_recent_proof(client, make_org, person):
    org = make_org()
    user_id, email = person
    add = f"/api/v1/organizations/{org.org_id}"
    with system_session() as db:
        db.add(m.Membership(organization_id=org.org_id, user_id=user_id, role_id=role_id(org, "owner")))
        db.execute(update(m.UserSession).where(m.UserSession.user_id == user_id).values(step_up_at=None))
    assert code_error(client.patch(f"{add}/policies", json={"max_autonomy": "test"}, headers=CSRF)) == "step_up_required"
    assert code_error(post(client, "/mfa/totp")) == "step_up_required"
    assert post(client, "/step-up", {"password": "wrong wrong wrong"}).status_code == 422
    assert post(client, "/step-up", {"password": PASSWORD}).status_code == 200
    secret, _ = enroll(client)
    assert code_error(post(client, "/step-up", {"password": PASSWORD})) == "mfa_needed"  # a password is not enough any more
    assert post(client, "/step-up", {"code": next_code(secret)}).status_code == 200
    assert client.patch(f"{add}/policies", json={"max_autonomy": "test"}, headers=CSRF).status_code == 200


def test_reset_by_a_manager_only_for_accounts_of_the_organization(client, make_org, person):
    org, other = make_org(), make_org()
    user_id, email = person
    enroll(client)
    add_member(org, email)
    with system_session() as db:
        member = db.scalar(select(m.Membership.id).where(m.Membership.user_id == user_id))
    url = f"/api/v1/organizations/{org.org_id}/members/{member}/mfa/reset"
    sign_in(client, add_member(org, f"{new_id('v')}@example.com", "viewer"))
    assert client.post(url, headers=CSRF).status_code == 403
    add_member(other, email)
    sign_in(client, org.user_id)
    assert code_error(client.post(url, headers=CSRF)) == "shared_account"
    with system_session() as db:
        db.delete(db.scalar(select(m.Membership).where(m.Membership.organization_id == other.org_id, m.Membership.user_id == user_id)))
    assert client.post(url, headers=CSRF).status_code == 204
    assert login(client, email).status_code == 200


# ---------------------------------------------------------------- passkeys, with an authenticator in software
class Authenticator:
    def __init__(self, origin="http://localhost:5273", rp="localhost"):
        self.key, self.id, self.origin, self.rp, self.count = ec.generate_private_key(ec.SECP256R1()), b"cred" * 8, origin, rp, 0

    def _data(self, flags: int, extra: bytes = b"") -> bytes:
        self.count += 1
        return hashlib.sha256(self.rp.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big") + extra

    def _client(self, kind: str, options: dict) -> bytes:
        return json.dumps({"type": kind, "challenge": options["challenge"], "origin": self.origin}).encode()

    def _out(self, **response) -> dict:
        return {"id": b64(self.id), "rawId": b64(self.id), "type": "public-key", "response": {k: b64(v) for k, v in response.items()}}

    def create(self, options: dict) -> dict:
        n = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")})
        data = self._data(0x45, bytes(16) + len(self.id).to_bytes(2, "big") + self.id + cose)
        return self._out(clientDataJSON=self._client("webauthn.create", options),
                         attestationObject=cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": data}))

    def get(self, options: dict) -> dict:
        data, client = self._data(0x05), self._client("webauthn.get", options)
        signature = self.key.sign(data + hashlib.sha256(client).digest(), ec.ECDSA(hashes.SHA256()))
        return self._out(clientDataJSON=client, authenticatorData=data, signature=signature)


def test_passkeys(client, person, monkeypatch):
    _, email = person
    monkeypatch.setattr(get_settings(), "dashboard_url", "http://localhost:5273")
    device = Authenticator()
    phished = Authenticator(origin="http://localhost.evil.example")
    options = post(client, "/mfa/passkeys/options").json()
    assert code_error(post(client, "/mfa/passkeys", {"credential": phished.create(options)})) == "invalid_passkey"
    created = device.create(post(client, "/mfa/passkeys/options").json())
    r = post(client, "/mfa/passkeys", {"name": "Laptop", "credential": created})
    assert r.status_code == 201 and len(r.json()["recovery_codes"]) == 10, r.text
    assert code_error(post(client, "/mfa/passkeys", {"credential": created})) == "invalid_passkey"  # replay
    r = login(client, email)
    assert r.status_code == 202 and "passkey" in r.json()["methods"]
    challenge = r.json()["challenge"]
    answer = device.get(post(client, "/mfa/verify/passkey-options", {"challenge": challenge}).json())
    stranger = Authenticator().get(post(client, "/mfa/verify/passkey-options", {"challenge": challenge}).json())
    assert post(client, "/mfa/verify", {"challenge": challenge, "passkey": stranger}).status_code == 422
    assert post(client, "/mfa/verify", {"challenge": challenge, "passkey": answer}).status_code == 422  # replaced by a newer request
    answer = device.get(post(client, "/mfa/verify/passkey-options", {"challenge": challenge}).json())
    assert post(client, "/mfa/verify", {"challenge": challenge, "passkey": answer}).status_code == 200


# ---------------------------------------------------------------- policies
def set_policy(client, org, **body):
    return client.patch(f"/api/v1/organizations/{org.org_id}/policies", json=body, headers=CSRF)


def test_ip_rules_apply_to_people_and_keys_and_do_not_lock_out(app, make_org):
    from fastapi.testclient import TestClient

    org = enterprise(make_org())
    inside, outside = TestClient(app, client=("203.0.113.5", 1)), TestClient(app, client=("198.51.100.9", 1))
    sign_in(inside, org.user_id)
    assert code_error(set_policy(inside, org, ip_allowlist=["198.51.100.0/24"])) == "would_lock_you_out"
    assert set_policy(inside, org, ip_allowlist=["203.0.113.0/24"]).status_code == 200
    assert inside.get("/api/v1/projects", headers=org.headers).status_code == 200
    spoofed = org.headers | {"X-Forwarded-For": "203.0.113.5"}
    for headers in (org.headers, spoofed):
        assert code_error(outside.get("/api/v1/projects", headers=headers)) == "ip_not_allowed"


def test_required_mfa_stops_members_without_it(client, make_org, person):
    org = make_org()
    _, email = person
    add_member(org, email)
    sign_in(client, org.user_id)
    assert code_error(set_policy(client, org, mfa_required=True)) == "would_lock_you_out"
    sign_in(client, org.user_id, mfa=True)
    assert set_policy(client, org, mfa_required=True).status_code == 200
    header = {"X-Organization-Id": org.org_id}
    login(client, email)
    assert code_error(client.get("/api/v1/projects", headers=header)) == "mfa_required"
    assert client.get("/api/v1/auth/me").json()["organizations"][0]["access"] == "mfa_required"
    enroll(client)  # still possible, and enough
    assert client.get("/api/v1/projects", headers=header).status_code == 200


def test_required_sso_needs_a_working_connection_and_keeps_a_way_back(client, make_org):
    org = enterprise(make_org())
    sign_in(client, org.user_id, mfa=True)
    assert code_error(set_policy(client, org, sso_required=True)) == "sso_not_ready"
    with system_session() as db:
        db.add(m.SsoConnection(organization_id=org.org_id, name="x", protocol="oidc", issuer="https://i.example", config={},
                               default_role_id=role_id(org, "viewer"), enabled=True, tested_at=m.now()))
    assert code_error(set_policy(client, org, sso_required=True)) == "owner_needs_mfa"
    enroll(client)
    assert set_policy(client, org, sso_required=True).status_code == 200
    header = {"X-Organization-Id": org.org_id}
    assert client.get("/api/v1/projects", headers=header).status_code == 200  # owner with MFA
    sign_in(client, org.user_id)
    assert code_error(client.get("/api/v1/projects", headers=header)) == "sso_required"
    sign_in(client, add_member(org, f"{new_id('a')}@example.com", "admin"), mfa=True)
    assert code_error(client.get("/api/v1/projects", headers=header)) == "sso_required"


def test_autonomy_and_retention_bounds_apply_at_once(client, make_org):
    org = make_org()
    with tenant_session(org.org_id) as db:
        db.get(m.Project, org.project_id).autonomy = "repair"
    sign_in(client, org.user_id)
    assert set_policy(client, org, max_autonomy="observe", retention_max_days=10).status_code == 200
    with tenant_session(org.org_id) as db:
        assert db.get(m.Project, org.project_id).autonomy == "observe"
        assert db.get(m.Organization, org.org_id).retention_days == 10
    r = client.patch(f"/api/v1/projects/{org.project_id}", json={"autonomy": "test"}, headers=org.headers)
    assert r.status_code == 422 and code_error(r) == "policy_autonomy"
    assert set_policy(client, org, retention_min_days=20).status_code == 422  # longer than the maximum
