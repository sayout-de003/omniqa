"""Signing in to an API, and telling "not signed in" from a defect. No network: a function plays the application."""

import json
from types import SimpleNamespace

import httpx
import pytest
from omniqa_contracts.enums import Autonomy
from omniqa_contracts.protocol import Account, ApiAuth, ExecuteScenarioInput
from omniqa_worker.api_engine import ApiRunner
from omniqa_worker.http_client import HttpClient, HttpResult, expects_refusal, observed_api_auth, signed_out
from omniqa_worker.redact import Redactor
from omniqa_worker.scenario_runner import Assertion

BASE = "https://app.test"
FORM = '<form method=post action=/login><input name=user><input type=password name=pw></form>'
AUTH = ApiAuth(token_url="/api/token", body="form")
ME = Account(role="staff", username="ana", password="S3cret!pw")


class App:
    """The API takes a bearer token, the pages take a cookie."""

    def __init__(self, token_works=True, cookie_works=False, both=False):
        self.token_works, self.cookie_works, self.both, self.log = token_works, cookie_works, both, []
        self.revoked = False

    def __call__(self, client, method, url, headers=None, json=None, data=None, **_):
        path, headers = httpx.URL(url).path, headers or {}
        self.log.append((method, path, headers.get("Authorization"), dict(client.cookies.items())))
        if path == "/login" and method == "GET":
            return 200, {}, FORM
        if path == "/login":
            client.cookies.set("session", "ok")
            return 303, {"Location": "/"}, ""
        if path == "/":
            return 200, {}, "<h1>Welcome</h1>"
        if path == "/api/token":
            if (data or json or {}).get("password") != ME.password:
                return 401, {}, "{}"
            client.cookies.set("csrf", "c1")
            return 200, {}, '{"access_token": "tok-12345678"}'
        if path == "/api/logout":
            self.revoked = True
            return 204, {}, ""
        if path == "/api/open":
            return 200, {}, "{}"
        token = self.token_works and not self.revoked and headers.get("Authorization") == "Bearer tok-12345678"
        if self.both:
            token = token and "csrf" in client.cookies
        cookie = self.cookie_works and "session" in client.cookies
        return (200, {}, '{"me": 1}') if token or cookie else (401, {}, "{}")


@pytest.fixture
def run(monkeypatch):
    def start(app, steps, account=ME, api_auth=AUTH, **spec):
        monkeypatch.setattr(HttpClient, "client", lambda self, cookies=None: httpx.Client(cookies=cookies))

        def fetch(self, client, method, url, **kw):
            full = str(httpx.URL(self.base_url).join(url))
            status, headers, body = app(client, method, full, **kw)
            r = HttpResult(method, full, status, headers, body, 1)
            self.log.append({"method": method, "url": full, "route": httpx.URL(full).path, "status": status, "ms": 1, "body": body})
            return r

        monkeypatch.setattr(HttpClient, "fetch", fetch)
        data = ExecuteScenarioInput.model_validate({
            "base_url": BASE, "scenario_execution_id": "e", "api_auth": api_auth,
            "scenario": {"key": "k", "title": "t", "category": "api", "adapter": "api", "steps": steps, **spec}})
        ctx = SimpleNamespace(
            input=data, account=lambda role: account if role == account.role else None, redactor=Redactor([]),
            policy=SimpleNamespace(autonomy=Autonomy.TEST, allow_destructive=True, allow_security_active=True),
            check_cancelled=lambda: None, event=lambda *a, **k: None, upload_json=lambda *a, **k: "ev", meter=lambda *a: None)
        return ApiRunner(ctx).run()

    return start


def call(url, *checks, method="GET", role="staff", **kw):
    return {"title": url, "do": {"action": "http_request", "method": method, "url": url, "auth_role": role, **kw},
            "assertions": list(checks)}


def status(*codes, **kw):
    return {"kind": "http_status", "one_of": list(codes), **kw}


def test_the_documented_sign_in_is_used_with_the_token_alone(run):
    app = App()
    assert run(app, [call("/api/items", status(200))]).status == "passed"
    assert app.log == [("POST", "/api/token", None, {}), ("GET", "/api/items", "Bearer tok-12345678", {})]


def test_token_and_cookie_go_together_only_when_the_token_alone_is_refused(run):
    app = App(both=True)
    assert run(app, [call("/api/items", status(200)), call("/api/items", status(200))]).status == "passed"
    used = [(bool(token), bool(cookies)) for _, path, token, cookies in app.log if path == "/api/items"]
    assert used == [(True, False), (True, True), (True, True)]


def test_a_cookie_application_still_works_beside_a_documented_token(run):
    assert run(App(token_works=False, cookie_works=True), [call("/api/items", status(200))]).status == "passed"
    assert run(App(cookie_works=True), [call("/api/items", status(200))], api_auth=None).status == "passed"


def test_the_accounts_own_address_comes_first(run):
    app = App()
    own = ME.model_copy(update={"api_login_url": "/api/token"})
    other = ApiAuth(token_url="/elsewhere")
    assert run(app, [call("/api/items", status(200))], account=own, api_auth=other).status == "passed"
    assert "/elsewhere" not in [path for _, path, *_ in app.log]


@pytest.mark.parametrize("checks", [[status(200)], [{"kind": "no_server_error"}], [status(400, 422)], []])
def test_a_refused_sign_in_blocks_and_is_no_defect(run, checks):
    r = run(App(token_works=False), [call("/api/items", *checks), call("/api/open", status(200))])
    assert (r.status, r.failure_classification) == ("blocked", "environment_failure")
    assert "did not accept the sign-in as staff" in r.summary
    assert [a.passed for a in r.assertions] == [None] * len(checks) and r.steps[1].status == "skipped"


def test_a_public_answer_does_not_prove_the_sign_in(run):
    r = run(App(token_works=False), [call("/api/open", status(200)), call("/api/items", status(200))])
    assert (r.status, r.failure_classification) == ("blocked", "environment_failure")


def test_a_401_after_the_sign_in_worked_is_a_result(run):
    app = App()
    normal = app.__call__

    def broken(client, method, url, **kw):
        return (401, {}, "{}") if url.endswith("/api/broken") else normal(client, method, url, **kw)

    r = run(broken, [call("/api/items", status(200)), call("/api/broken", status(200))])
    assert (r.status, r.failure_classification) == ("failed", "application_failure")


def test_signed_out_and_ended_sessions_are_still_tested(run):
    app = App(cookie_works=True)
    r = run(app, [call("/api/items", status(401, 403), role=None), call("/api/items", status(200)), call("/api/logout", method="POST"),
                  call("/api/items", status(401))])
    assert r.status == "passed", r.summary  # and no second identity hid that the session ended
    assert run(App(), [call("/api/items", status(401), role=None, headers={"Authorization": "Bearer bad"})]).status == "passed"
    # The defect such a scenario looks for: the token still works after signing out.
    leak = App()
    leak.revoked = False
    r = run(lambda c, m, u, **k: (204, {}, "") if u.endswith("logout") else leak(c, m, u, **k),
            [call("/api/items", status(200)), call("/api/logout", method="POST"), call("/api/items", status(401))])
    assert r.status == "failed"


def test_a_refusal_is_no_proof_when_only_a_token_counts(run):
    normal = App()

    def app(client, method, url, **kw):
        code, headers, body = normal(client, method, url, **kw)
        return code, {"WWW-Authenticate": "Bearer"} if code == 401 else headers, body

    denied = [call("/api/admin", status(401, 403))]
    assert run(app, denied, api_auth=None).status == "blocked"  # came with a cookie: any visitor is refused like that
    normal.revoked = True
    assert run(app, denied).status == "passed"  # came with a token


def test_a_wrong_password_is_reported_once_and_blocks(run):
    app = App()
    wrong = ME.model_copy(update={"password": "nope", "api_login_url": "/api/token"})
    r = run(app, [call("/api/items", status(200))], account=wrong, api_auth=None)
    assert r.status == "blocked" and "failed with status 401" in r.summary
    assert [path for _, path, *_ in app.log].count("/api/token") == 1


def test_which_answers_mean_signed_out():
    def answer(code, location=None, url=f"{BASE}/x"):
        return HttpResult("GET", url, code, {"Location": location} if location else {}, "", 1)

    assert signed_out(answer(401)) and signed_out(answer(302, "/login?next=/x")) and signed_out(answer(303, f"{BASE}/users/sign_in"))
    assert not any(map(signed_out, [answer(403), answer(302, "/items"), answer(302, "/login", f"{BASE}/logout/session"), answer(200)]))


@pytest.mark.parametrize(("check", "expected"), [
    ({"kind": "http_status", "one_of": [401, 403]}, True), ({"kind": "http_status", "op": "gte", "number": 400}, True),
    ({"kind": "http_status", "op": "lt", "number": 500}, False), ({"kind": "http_status", "one_of": [422]}, False),
    ({"kind": "count_success", "op": "eq", "number": 0}, True), ({"kind": "json_path", "expression": "a", "value": 1}, False)])
def test_when_a_refusal_is_expected(check, expected):
    assert expects_refusal([Assertion(**check)]) is expected


def test_sign_in_is_learned_from_the_page():
    sent = json.dumps({"mail": "ana", "secret": ME.password})
    good = ("POST", f"{BASE}/api/session", sent, 200, '{"data": {"token": "tok-12345678"}}', "")
    found = observed_api_auth([("POST", f"{BASE}/track", "{}", 200, "{}", ""), good], ME)
    assert (found.token_url, found.username_field, found.password_field, found.token_path) == (
        f"{BASE}/api/session", "mail", "secret", "data.token")
    assert observed_api_auth([(*good[:3], 401, *good[4:])], ME) is None
    assert observed_api_auth([("POST", f"{BASE}/login", f"user=ana&pw={ME.password}", 200, "", "s=1")], ME) is None
