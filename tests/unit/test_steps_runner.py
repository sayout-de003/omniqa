"""Sessions, simultaneous requests, captured numbers and faults, without a browser or a network."""

from json import dumps
from threading import Lock
from types import SimpleNamespace

import httpx
import pytest
from omniqa_contracts.enums import Autonomy
from omniqa_contracts.protocol import Account, ApiAuth, ExecuteScenarioInput, NetworkPolicy
from omniqa_contracts.scenario import Fault, HttpRequest, Step, Together, http_requests
from omniqa_worker.api_engine import ApiRunner
from omniqa_worker.browser.network import Rule, by_application, url_matcher
from omniqa_worker.desktop import handler as desktop
from omniqa_worker.desktop.driver import DriverError
from omniqa_worker.http_client import HttpClient, HttpResult
from omniqa_worker.mobile import handler as mobile
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.redact import Redactor

BASE = "https://app.test"
AUTH = ApiAuth(token_url="/api/token")
PEOPLE = {r: Account(role=r, username=r, password="S3cret!pw") for r in ("staff", "boss")}


class App:
    """A stock of tickets. Tokens name their owner; a visitor who is not signed in has a cart in a cookie."""

    def __init__(self, stock=1):
        self.stock, self.log, self.carts, self.lock = stock, [], 0, Lock()

    def __call__(self, client, method, url, headers=None, json=None, **_):
        path, token = httpx.URL(url).path, (headers or {}).get("Authorization", "")
        self.log.append((method, path, token.removeprefix("Bearer tok-")))
        if path == "/api/token":
            return 200, dumps({"access_token": f"tok-{json['username']}"})
        if path == "/api/me":
            return (200, dumps({"me": token[11:]})) if token else (401, "{}")
        if path == "/api/cart":
            if "cart" not in client.cookies:
                self.carts += 1
                client.cookies.set("cart", f"c{self.carts}")
            return 200, dumps({"cart": client.cookies["cart"]})
        if path == "/api/tickets":
            return 200, dumps({"left": self.stock, "list": [1, 2, 3], "total": 0.30000000000000004, "text": "x"})
        if path == "/api/take":
            if not token:
                return 401, "{}"
            with self.lock:
                self.stock -= 1
                return (201, '{"id": 1}') if self.stock >= 0 else (409, "{}")
        return (500, "{}") if path == "/api/broken" else (200, "Total: 1.234,50 EUR")


@pytest.fixture
def run(monkeypatch):
    def start(app, steps, policy=None, people=PEOPLE, **spec):
        monkeypatch.setattr(HttpClient, "client", lambda self, cookies=None: httpx.Client(cookies=cookies))

        def fetch(self, client, method, url, **kw):
            full = str(httpx.URL(self.base_url).join(url))
            status, body = app(client, method, full, **{k: v for k, v in kw.items() if k in ("headers", "json")})
            self.log.append({"method": method, "url": full, "route": httpx.URL(full).path, "status": status, "ms": 1, "body": body,
                             "session": self.session})
            return HttpResult(method, full, status, {}, body, 1)

        monkeypatch.setattr(HttpClient, "fetch", fetch)
        network = NetworkPolicy(allowed_hosts=["app.test"], **(policy or {}))
        ctx = SimpleNamespace(
            input=ExecuteScenarioInput.model_validate({
                "base_url": BASE, "scenario_execution_id": "e", "api_auth": AUTH,
                "scenario": {"key": "k", "title": "t", "category": "api", "adapter": "api", "steps": steps, **spec}}),
            account=lambda role: people.get(role), redactor=Redactor([]), proxy=FilteringProxy(network), uploads=[],
            policy=SimpleNamespace(autonomy=Autonomy.TEST, allow_destructive=True, allow_security_active=True, network=network),
            check_cancelled=lambda: None, event=lambda *a, **k: None, meter=lambda *a: None)
        ctx.upload_json = lambda *a, **k: ctx.uploads.append(dumps(a[1], default=str)) or "ev"
        start.ctx = ctx
        return ApiRunner(ctx).run()

    return start


def do(action, *checks, **kw):
    optional = kw.pop("optional", False)
    return {"title": action, "do": {"action": action, **kw}, "assertions": list(checks), "optional": optional}


def get(url, *checks, **kw):
    return do("http_request", *checks, method="GET", url=url, **kw)


def value(path, expected):
    return {"kind": "json_path", "expression": path, "value": expected}


def holds(text):
    return {"kind": "expression", "expression": text}


def test_every_session_has_its_own_sign_in_and_its_own_last_answer(run):
    r = run(App(), [do("login", role="staff"), get("/api/me", value("me", "staff")), do("use_session", name="other", role="boss"),
                  get("/api/me", value("me", "boss")), do("use_session", value("me", "staff"), name="main"),
                  do("use_session", value("me", "boss"), name="other", role="boss")])
    assert r.status == "passed", r.summary


def test_guests_keep_their_own_cookies_only_with_sessions(run):
    r = run(App(), [get("/api/cart", value("cart", "c1")), do("use_session", name="b"), get("/api/cart", value("cart", "c2")),
                    do("use_session", name="main"), get("/api/cart", value("cart", "c1"))])
    assert r.status == "passed", r.summary
    assert run(App(), [get("/api/cart"), get("/api/cart", value("cart", "c2"))]).status == "passed"


def test_a_server_error_of_another_session_counts(run):
    r = run(App(), [do("use_session", name="b"), get("/api/broken"), do("use_session", {"kind": "no_server_error"}, name="main")])
    assert r.status == "failed" and r.failed_requests[0]["route"] == "/api/broken"


@pytest.mark.parametrize(("step", "why"), [
    (do("use_session", name="b", role="ghost", optional=True), "No test account"),
    (do("use_session", name="main", role="boss"), "already open as a guest"),
    (do("use_session", name="b", same_user_tab=True), "only in browser scenarios"),
    (do("conditions", network="slow"), "only in browser scenarios"),
    (do("fault", url_pattern="/api/*", answer="error_500"), "only in browser scenarios")])
def test_what_the_api_engine_cannot_do_blocks(run, step, why):
    r = run(App(), [step, get("/api/tickets")])
    assert r.status == "blocked" and why in r.summary and r.steps[1].status == "skipped"


def test_no_more_than_a_few_sessions(run):
    r = run(App(), [do("use_session", name=n) for n in "bcdefg"])
    assert r.status == "blocked" and "at most 6" in r.summary


def take(*checks, roles=("staff", "boss"), **kw):
    return do("together", *checks, requests=[{"action": "http_request", "method": "POST", "url": "/api/take", "auth_role": x, **kw}
                                             for x in roles])


def success(op, number):
    return {"kind": "count_success", "op": op, "number": number}


def test_together_feeds_the_checks_on_all_answers(run):
    app = App(stock=1)
    r = run(app, [take(success("eq", 1), {"kind": "same_status_all", "one_of": [201, 409]})])
    assert r.status == "passed", r.summary
    assert app.log[:2] == [("POST", "/api/token", ""), ("POST", "/api/token", "")]  # both sign in before the first one leaves
    assert '"together": 2' in run.ctx.uploads[0]
    assert run(App(stock=9), [take(success("lte", 1), repeat=3)]).status == "failed"


def test_the_last_request_answers_the_checks_on_one(run):
    ask = [{"action": "http_request", "method": "GET", "url": x} for x in ("/api/cart", "/api/tickets")]
    assert run(App(), [do("together", value("left", 1), {"kind": "http_status", "number": 200}, requests=ask)]).status == "passed"


def test_a_refused_sign_in_is_no_proof_that_only_one_succeeds(run):
    def app(client, method, url, **kw):
        return (200, '{"access_token": "tok-12345678"}') if url.endswith("token") else (401, "{}")

    r = run(app, [take(success("lte", 1))])
    assert (r.status, r.failure_classification) == ("blocked", "environment_failure")


@pytest.mark.parametrize(("policy", "kw", "why"), [
    ({"requests_per_second": 1}, {}, "same moment"), ({"max_requests": 1}, {}, "budget"), ({}, {"repeat": 11}, "At most 20")])
def test_limits_are_respected(run, policy, kw, why):
    app = App()
    r = run(app, [take(**kw)], policy=policy)
    assert r.status == "blocked" and why in r.summary and app.stock == 1


def test_captured_numbers_are_compared(run):
    look = get("/api/tickets")
    r = run(App(stock=5), [
        look, do("extract", var="before", source="json", expression="left"), do("login", role="staff"),
        do("http_request", method="POST", url="/api/take"), look,
        do("extract", holds("after == before - 1"), var="after", source="json", expression="left"),
        do("extract", holds("n == 3"), var="n", source="json_length", expression="list"),
        do("extract", holds("total == 0.1 + 0.2"), var="total", source="json", expression="total"),
        get("/"), do("extract", holds("amount == 1234.5"), var="amount", source="number")])
    assert r.status == "passed", r.summary
    r = run(App(), [look, do("extract", holds("left == 2"), var="left", source="json", expression="left")])
    assert r.status == "failed" and "left = 1" in r.summary


def test_a_missing_or_old_value_is_not_evaluable_and_never_false(run):
    look = get("/api/tickets")
    again = [look, do("extract", var="n", source="json", expression="left"),
             do("extract", holds("n == 7"), var="n", source="json", expression="gone", optional=True), get("/", holds("n == 7"))]
    for steps in ([look | {"assertions": [holds("a == 1")]}], again, [look | {"assertions": [holds("a.b == 1")]}],
                  [look, do("extract", holds("n == 1"), var="n", source="json", expression="text")]):
        r = run(App(), steps)
        assert r.status == "blocked" and r.assertions[-1].passed is None
    assert run(App(), [look, do("extract", var="n", source="json_length", expression="left")]).status == "blocked"


def test_text_of_the_application_never_becomes_a_part_of_an_expression(run):
    def app(*_a, **_k):
        return 200, '{"n": "1 == 1 or 1"}'

    r = run(app, [get("/"), do("extract", holds("n == 2"), var="n", source="json", expression="n")])
    assert r.assertions[0].passed is None


def test_cleanup_starts_in_the_first_session(run):
    app = App()
    run(app, [do("login", role="staff"), do("use_session", name="b", role="boss"), get("/api/me", {"kind": "http_status", "number": 404})],
        cleanup=[get("/api/me")])
    assert [who for _, path, who in app.log if path == "/api/me"] == ["boss", "staff"]


def test_persona_is_recorded(run):
    assert run(App(), [get("/")], persona="impatient").environment["persona"] == "impatient"


# ---------------------------------------------------------------- faults
def rule(pattern, method=None, times=1):
    return Rule(Fault(url_pattern=pattern, method=method, answer="error_500", times=times), url_matcher(pattern), times)


@pytest.mark.parametrize(("pattern", "method", "request_", "hit"), [
    ("/api/orders", None, ("POST", f"{BASE}/api/orders?x=1", "fetch"), True),
    ("/api/*/lines", None, ("GET", f"{BASE}/api/7/lines", "xhr"), True),
    ("/api/orders", "post", ("GET", f"{BASE}/api/orders", "fetch"), False),
    ("/api/orders", None, ("OPTIONS", f"{BASE}/api/orders", "fetch"), False),
    ("/cart", None, ("GET", f"{BASE}/login?next=/cart", "document"), False),
    ("?next=", None, ("GET", f"{BASE}/login?next=/cart", "document"), True),
    ("a.c", None, ("GET", f"{BASE}/abc", "fetch"), False),
    ("*", None, ("GET", f"{BASE}/app.js", "script"), False),
    ("*", None, ("GET", f"{BASE}/api/x", "fetch"), True)])
def test_which_requests_a_fault_means(pattern, method, request_, hit):
    assert rule(pattern, method).matches(*request_) is hit


def test_only_the_application_is_blamed():
    assert by_application({"status": 500}) and not by_application({"status": 500, "injected": "error_500"})
    assert by_application({"status": 500, "injected": "after_send", "reached_application": True})


# ---------------------------------------------------------------- limits and other engines
def test_the_rate_limit_leaves_room_for_a_group():
    p = FilteringProxy(NetworkPolicy(allowed_hosts=["a.test"], requests_per_second=10))
    assert p.seconds_until(10) == 0 and p.seconds_until(11) is None
    p._tokens = 0
    assert 0.5 < p.seconds_until(10) <= 1


def test_requests_inside_together_are_found():
    one = HttpRequest(method="GET", url="/")
    assert http_requests(one) == [one] and len(http_requests(Together(requests=[one, one]))) == 2


@pytest.mark.parametrize("engine", [desktop, mobile])
@pytest.mark.parametrize("action", [
    {"action": "use_session", "name": "b"}, {"action": "conditions", "network": "slow"},
    {"action": "fault", "url_pattern": "/", "answer": "empty"}, {"action": "extract", "var": "n", "source": "json_length"},
    {"action": "together", "requests": [{"action": "http_request", "method": "GET", "url": "/"}] * 2}])
def test_other_engines_say_that_they_cannot(engine, action):
    ctx = SimpleNamespace(accounts=[], input=SimpleNamespace(scenario=SimpleNamespace(user_role=None)))
    with pytest.raises(DriverError) as e:
        engine.Session(ctx, None).do(Step(title="x", do=action))
    assert e.value.code == "unsupported"
