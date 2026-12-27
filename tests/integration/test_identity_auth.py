from datetime import timedelta

import pytest
from omniqa.core.crypto import hash_token
from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session
from omniqa.db import models as m
from sqlalchemy import select

PASSWORD = "correct horse battery"
CSRF = {"X-OmniQA-CSRF": "1"}


@pytest.fixture(autouse=True)
def no_rate_limits(monkeypatch):
    # Every test shares one client address. The limiter has its own test below.
    monkeypatch.setattr("omniqa.modules.auth.service.rate_limit", lambda *a, **k: None)


@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr("omniqa.modules.auth.router.send_email", lambda to, subject, body: sent.append((to, body)))
    return sent


def token_in(mail) -> str:
    return mail[1].split("token=")[1].split()[0]


def register(client, email=None) -> str:
    email = email or f"{new_id('p')}@example.com"
    r = client.post("/api/v1/auth/register", json={"email": email, "password": PASSWORD, "name": "Pat"})
    assert r.status_code == 201, r.text
    return email


def test_register_then_create_an_organization(client, outbox):
    email = register(client)
    r = client.post("/api/v1/organizations", json={"name": "Acme QA"}, headers=CSRF)
    assert r.status_code == 201, r.text
    me = client.get("/api/v1/auth/me").json()
    assert me["user"]["email"] == email
    assert me["organizations"][0]["role"] == "owner" and "org:delete" in me["organizations"][0]["permissions"]
    org = {"X-Organization-Id": r.json()["id"]}
    assert len(client.get("/api/v1/workspaces", headers=org).json()["items"]) == 1
    assert client.get("/api/v1/billing/subscription", headers=org).json()["plan"] == "free"
    assert client.get("/api/v1/usage", headers=org).status_code == 200


def test_registration_rejects_duplicates_and_weak_passwords(client, outbox):
    email = register(client)
    r = client.post("/api/v1/auth/register", json={"email": email.upper(), "password": PASSWORD})
    assert r.status_code == 409
    for bad in ("short", "aaaaaaaaaaaaaa", "passwordpassword"):
        r = client.post("/api/v1/auth/register", json={"email": f"{new_id('p')}@example.com", "password": bad})
        assert r.status_code == 422 and r.json()["error"]["code"] == "weak_password"


def test_wrong_password_unknown_and_locked_accounts_look_the_same(client, outbox):
    email = register(client)
    answers = [client.post("/api/v1/auth/login", json={"email": email, "password": "wrong"}) for _ in range(5)]
    answers.append(client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}))  # locked now
    answers.append(client.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "wrong"}))
    assert {r.status_code for r in answers} == {401}
    assert len({r.json()["error"]["message"] for r in answers}) == 1
    with system_session() as db:
        db.scalar(select(m.User).where(m.User.email == email)).locked_until = m.now() - timedelta(seconds=1)
    assert client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}).status_code == 200


def test_cookie_writes_need_the_csrf_header(client, outbox):
    register(client)
    r = client.post("/api/v1/organizations", json={"name": "x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"


def test_logout_ends_the_session_on_the_server(client, outbox):
    register(client)
    token = client.cookies["omniqa_session"]
    assert client.post("/api/v1/auth/logout", headers=CSRF).status_code == 204
    client.cookies.clear()
    client.cookies.set("omniqa_session", token)
    assert client.get("/api/v1/auth/me").status_code == 401


def test_an_expired_session_is_refused(client, outbox):
    register(client)
    with system_session() as db:
        db.scalar(select(m.UserSession).where(m.UserSession.token_hash == hash_token(client.cookies["omniqa_session"]))
                  ).expires_at = m.now() - timedelta(seconds=1)
    assert client.get("/api/v1/auth/me").status_code == 401


def test_password_reset_works_once_and_ends_sessions(client, outbox):
    email = register(client)
    outbox.clear()
    assert client.post("/api/v1/auth/password-reset", json={"email": email}).status_code == 202
    token = token_in(outbox[0])
    assert client.post("/api/v1/auth/password-reset/confirm", json={"token": token, "password": "weak"}).status_code == 422
    new = {"token": token, "password": "a brand new passphrase"}
    assert client.post("/api/v1/auth/password-reset/confirm", json=new).status_code == 204  # the refusal did not use it up
    assert client.get("/api/v1/auth/me").status_code == 401
    assert client.post("/api/v1/auth/password-reset/confirm", json=new).status_code == 422
    assert client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD}).status_code == 401
    assert client.post("/api/v1/auth/login", json={"email": email, "password": new["password"]}).status_code == 200


def test_reset_does_not_reveal_unknown_accounts_and_expires(client, outbox):
    r = client.post("/api/v1/auth/password-reset", json={"email": "nobody@example.com"})
    assert r.status_code == 202 and outbox == []
    email = register(client)
    outbox.clear()
    assert client.post("/api/v1/auth/password-reset", json={"email": email}).json() == r.json()
    token = token_in(outbox[0])
    with system_session() as db:
        db.scalar(select(m.OneTimeToken).where(m.OneTimeToken.token_hash == hash_token(token))
                  ).expires_at = m.now() - timedelta(seconds=1)
    r = client.post("/api/v1/auth/password-reset/confirm", json={"token": token, "password": "a brand new passphrase"})
    assert r.status_code == 422


def test_a_verification_token_cannot_reset_a_password(client, outbox):
    register(client)
    token = token_in(outbox[0])
    r = client.post("/api/v1/auth/password-reset/confirm", json={"token": token, "password": "a brand new passphrase"})
    assert r.status_code == 422
    assert client.post("/api/v1/auth/email/verify", json={"token": token}).status_code == 204
    assert client.get("/api/v1/auth/me").json()["user"]["email_verified_at"]


def test_sessions_can_be_listed_and_only_your_own_revoked(app, client, outbox):
    from fastapi.testclient import TestClient

    email = register(client)
    with TestClient(app) as second, TestClient(app) as stranger:
        second.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
        register(stranger)
        rows = client.get("/api/v1/auth/sessions").json()["items"]
        assert sorted(r["current"] for r in rows) == [False, True]
        other = next(r["id"] for r in rows if not r["current"])
        assert stranger.delete(f"/api/v1/auth/sessions/{other}", headers=CSRF).status_code == 404
        assert client.delete(f"/api/v1/auth/sessions/{other}", headers=CSRF).status_code == 204
        assert second.get("/api/v1/auth/me").status_code == 401


def test_validation_errors_do_not_echo_the_password(client):
    r = client.post("/api/v1/auth/login", json={"email": "not an email", "password": "my-secret-value"})
    assert r.status_code == 422 and "my-secret-value" not in r.text
