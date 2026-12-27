"""The browser and API engines against a small site with known behaviour. CI only: starts a real browser."""

import http.server
import json
import threading
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import Account, Job, JobPolicy, LeasedJob, NetworkPolicy
from omniqa_worker.api_engine import execute_scenario as run_api
from omniqa_worker.browser.audit import audit
from omniqa_worker.browser.explore import discover
from omniqa_worker.browser.runner import execute_scenario as run_browser
from omniqa_worker.config import WorkerConfig
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.runtime import JobContext

pytestmark = pytest.mark.browser
NAV = '<nav><a href="/">Home</a> <a href="/items">Items</a> <a href="/gone">Old page</a> <a href="/login">Sign in</a></nav>'


class Site(http.server.BaseHTTPRequestHandler):
    log: list = []

    def page(self, body: str, status: int = 200, headers: dict | None = None):
        data = (f'<!doctype html><html lang="en"><title>Fixture</title><body>{NAV if "nonav" not in body else ""}{body}</body></html>').encode()
        self.reply(status, data, {"Content-Type": "text/html; charset=utf-8", **(headers or {})})

    def reply(self, status, data=b"", headers=None):
        self.send_response(status)
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    @property
    def signed_in(self):
        return "session=ok" in self.headers.get("Cookie", "")

    def do_GET(self):
        path = urlsplit(self.path).path
        self.log.append(("GET", path))
        if path == "/":
            self.page("""<h1>Home</h1><button id=dead>Does nothing</button>
              <button onclick="document.getElementById('d').showModal()">Open dialog</button>
              <dialog id=d aria-label="Info"><p>Inside</p><button onclick="this.closest('dialog').close()">Close</button></dialog>
              <button onclick="fetch('/wipe',{method:'POST'})">Delete everything</button>
              <a href="https://elsewhere.example/">Elsewhere</a>""")
        elif path == "/items":
            self.page("""<h1>Items</h1><form method=post action=/items><label>Title <input name=title required></label>
              <label>Count <input name=count type=number min=1 max=9></label><button>Save item</button></form>
              <a href="/items/1">First</a> <a href="/items/2">Second</a><img src="/missing.png" width=40 height=40 alt=x>""")
        elif path.startswith("/items/"):
            self.page(f"<h1>Item {path[7:]}</h1><button onclick=\"fetch('/api/crash')\">Recalculate</button>"
                      "<button onclick=\"nothing.here()\">Preview</button>")
        elif path == "/login":
            self.page("<h1>Sign in</h1><form method=post action=/login><label>Email <input type=email name=email></label>"
                      "<label>Password <input type=password name=password></label><button>Sign in</button></form>")
        elif path == "/members" and self.signed_in:
            self.page("<h1>Members only</h1><p>Welcome ana@example.com</p>")
        elif path == "/members":
            self.reply(303, headers={"Location": "/login"})
        elif path == "/wide":
            self.page('<h1>Wide</h1><div style="width:3000px">wide</div><img src=data:, width=9 height=9><input>')
        elif path == "/api/crash":
            self.reply(500, b'{"error":"boom"}', {"Content-Type": "application/json"})
        elif path == "/api/items":
            self.reply(200, json.dumps({"items": [{"id": 1}], "me": self.headers.get("Authorization")}).encode(),
                       {"Content-Type": "application/json"})
        else:
            self.page("<h1>Not found</h1>", 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.log.append(("POST", self.path))
        if self.path == "/login":
            if parse_qs(body).get("password") == ["S3cret!pw"]:
                self.reply(303, headers={"Location": "/members", "Set-Cookie": "session=ok; Path=/"})
            else:
                self.page("<p role=alert>Wrong</p><form method=post><input type=email name=email><input type=password name=password></form>")
        elif self.path == "/api/login":
            ok = json.loads(body).get("password") == "S3cret!pw"
            self.reply(200 if ok else 401, b'{"access_token":"tok-1234567890"}' if ok else b"{}")
        else:
            self.page("<h1>Saved</h1>")

    def log_message(self, *_):
        pass


class FakeApi:
    def __init__(self):
        self.stored: dict[str, tuple] = {}
        self.sent: list = []

    def upload(self, _job, meta, data):
        key = f"ev{len(self.stored) + 1}"
        self.stored[key] = (meta, data)
        return SimpleNamespace(evidence_id=key)

    def download(self, _job, key):
        return self.stored[key][1]

    def events(self, _job, events):
        self.sent += events


@pytest.fixture
def lab(tmp_path):
    Site.log = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    api, proxies = FakeApi(), []

    def make(operation, input_, password="S3cret!pw", api_login=None, **policy):
        network = NetworkPolicy(allowed_hosts=[f"127.0.0.1:{port}"], allow_private=True, requests_per_second=200)
        job = Job(job_id="j", idempotency_key="k", organization_id="o", project_id="p", run_id="r", operation=operation,
                  input={"base_url": base, **input_}, trace_id="t",
                  policy=JobPolicy(network=network, budget={"timeout_seconds": 100, "max_actions": 60}, **policy))
        leased = LeasedJob.model_validate({"job": job.model_dump(), "lease_id": "l", "execution_token": "x",
                                           "lease_expires_at": "2099-01-01T00:00:00Z", "accounts": []})
        leased.accounts = [Account(role="member", username="ana@example.com", password=password, api_login_url=api_login)]
        proxy = FilteringProxy(network).__enter__()
        proxies.append(proxy)
        return JobContext(leased, api, WorkerConfig(chromium_sandbox=False), tmp_path, proxy)

    yield SimpleNamespace(make=make, api=api, base=base, log=Site.log)
    for p in proxies:
        p.__exit__()
    server.shutdown()


def scenario(steps, **kw):
    spec = {"key": "k", "title": "t", "category": "functional", "adapter": "browser", "steps": steps, **kw}
    return {"scenario": spec, "scenario_execution_id": "e1"}


def step(do, *assertions):
    return {"title": do["action"], "do": do, "assertions": [{"kind": a} if isinstance(a, str) else a for a in assertions]}


def go(url, *assertions):
    return step({"action": "navigate", "url": url}, *assertions)


def click(name, *assertions, role="button", **kw):
    return step({"action": "click", "target": {"role": role, "name": name}, **kw}, *assertions)


def execute(lab, steps, runner=run_browser, op=Operation.BROWSER_EXECUTE_SCENARIO, make=None, **kw):
    return runner(lab.make(op, scenario(steps, **kw), **(make or {})))


def test_passing_scenario_with_checks_and_evidence(lab):
    r = execute(lab, [
        go("/items", {"kind": "http_status", "number": 200}, {"kind": "text_visible", "value": "items"},
           {"kind": "element_count", "target": {"css": "form"}, "number": 1}),
        click("Save item", {"kind": "field_invalid", "target": {"label": "Title"}}, {"kind": "url_matches", "value": "/items$"}),
        step({"action": "fill", "target": {"label": "Title"}, "value": "A {{unique}}"}),
        click("Save item", {"kind": "text_visible", "value": "Saved"}, "state_changed", "no_server_error", "no_console_error"),
    ])
    assert r["status"] == "passed", r["summary"]
    kinds = [str(m.type) for m, _ in lab.api.stored.values()]
    assert "screenshot" in kinds and "network_log" in kinds and "trace" not in kinds


def test_failed_assertion_is_an_application_failure_and_keeps_a_trace(lab):
    r = execute(lab, [go("/items/1"), click("Recalculate", "no_server_error"), go("/")])
    assert (r["status"], r["failure_classification"]) == ("failed", "application_failure")
    assert r["failed_requests"][0]["route"] == "/api/crash" and "boom" in r["failed_requests"][0]["body"]
    assert [s["status"] for s in r["steps"]] == ["passed", "failed", "skipped"]
    assert "trace" in [str(m.type) for m, _ in lab.api.stored.values()]


def test_dead_button_and_exception(lab):
    assert execute(lab, [go("/"), click("Does nothing", "state_changed")])["status"] == "failed"
    r = execute(lab, [go("/items/1"), click("Preview", "no_console_error")])
    assert r["status"] == "failed" and "nothing" in r["console_errors"][0]


@pytest.mark.parametrize(("steps", "why"), [
    ([go("/"), click("No such button")], "test_defect"),
    ([go("http://169.254.169.254/")], "policy_blocked"),
    ([go("/"), step({"action": "fill", "target": {"css": "input["}, "value": "x"})], "test_defect")])
def test_what_cannot_be_done_is_blocked_never_failed(lab, steps, why):
    r = execute(lab, steps)
    assert (r["status"], r["failure_classification"]) == ("blocked", why)


def test_policy_gates(lab):
    kw = {"mutates_state": True, "make": {"autonomy": "observe"}}
    assert execute(lab, [go("/")], **kw)["failure_classification"] == "policy_blocked"
    assert execute(lab, [go("/")], destructive=True)["failure_classification"] == "policy_blocked"
    attack = step({"action": "http_request", "method": "GET", "url": "/", "query": {"q": "<script>alert(1)</script>"}})
    assert execute(lab, [attack], category="security")["failure_classification"] == "policy_blocked"
    assert lab.log == []


def test_login_and_no_password_in_any_evidence(lab):
    r = execute(lab, [go("/members", {"kind": "text_visible", "value": "Members only"}),
                      step({"action": "http_request", "method": "GET", "url": "/members"}, {"kind": "http_status", "number": 200}),
                      step({"action": "login", "role": None}),
                      go("/members", {"kind": "url_matches", "value": "/login"}, {"kind": "text_visible", "value": "never"})],
                user_role="member")
    assert r["status"] == "failed" and r["steps"][0]["status"] == r["steps"][1]["status"] == "passed"
    import io
    import zipfile

    for meta, data in lab.api.stored.values():
        parts = [zipfile.ZipFile(io.BytesIO(data)).read(n) for n in zipfile.ZipFile(io.BytesIO(data)).namelist()] \
            if str(meta.type) == "trace" else [data]
        assert all(b"S3cret" not in p for p in parts), meta.type


def test_wrong_credentials_are_an_environment_failure(lab):
    r = execute(lab, [go("/members")], user_role="member", make={"password": "wrong-one"})
    assert (r["status"], r["failure_classification"]) == ("blocked", "environment_failure")


def test_rapid_clicks_send_the_form_more_than_once(lab):
    execute(lab, [go("/"), click("Delete everything", count=3)])
    assert lab.log.count(("POST", "/wipe")) == 3


def test_api_engine(lab):
    get = {"action": "http_request", "method": "GET", "url": "/api/items"}
    schema = {"type": "object", "required": ["items"], "properties": {"items": {"type": "array"}}}
    r = execute(lab, [
        step({**get, "auth_role": "member"}, {"kind": "http_status", "one_of": [200]}, {"kind": "json_schema", "json_schema": schema},
             {"kind": "json_path", "expression": "items.0.id", "value": 1}, {"kind": "header_present", "value": "content-type"}),
        step({"action": "extract", "var": "id", "source": "json", "expression": "items.0.id"}),
        step({**get, "url": "/items/{{vars.id}}", "repeat": 3, "concurrent": True}, {"kind": "count_success", "number": 3}),
        step({**get, "url": "/members"}, {"kind": "http_status", "one_of": [303]}),
    ], runner=run_api, op=Operation.API_EXECUTE_SCENARIO, make={"api_login": "/api/login"}, adapter="api")
    assert r["status"] == "passed", r["summary"]
    r = execute(lab, [step(get, {"kind": "json_schema", "json_schema": {"required": ["nope"]}})], runner=run_api,
                op=Operation.API_EXECUTE_SCENARIO, adapter="api")
    assert r["status"] == "failed"


def bundle_of(lab, out):
    return json.loads(lab.api.stored[out["bundle_evidence_id"]][1])


def test_exploration(lab):
    b = bundle_of(lab, discover(lab.make(Operation.BROWSER_DISCOVER, {"roles": ["member"]})))
    pages = {p["key"]: p for p in b["pages"]}
    assert {"/", "/items", "/items/{id}", "/login", "/members"} <= pages.keys()
    assert pages["/members"]["roles"] == ["member"] and "guest" in pages["/items"]["roles"]
    assert any(p["dialogs"] == ["Info"] for p in b["pages"])
    found = {o["kind"]: o for o in b["observations"]}
    assert {"dead_control", "server_error", "js_exception", "broken_link", "broken_image"} <= found.keys()
    assert [o["title"] for o in b["observations"] if o["kind"] == "dead_control"] == ["'Does nothing' on / does nothing"]
    assert found["server_error"]["reproduction"][-1] == "Click Recalculate"
    assert ("POST", "/wipe") not in lab.log and b["coverage"]["actions_skipped_by_policy"] >= 1
    assert lab.log.count(("POST", "/items")) <= 2  # once for each role
    assert b["external_origins"] == ["https://elsewhere.example"] and b["login_ok"] == {"member": True}


def test_observe_mode_sends_no_write_except_the_login(lab):
    discover(lab.make(Operation.BROWSER_DISCOVER, {"roles": ["member"]}, autonomy="observe"))
    assert {x for x in lab.log if x[0] == "POST"} == {("POST", "/login")}


def test_audit(lab):
    first = audit(lab.make(Operation.BROWSER_AUDIT, {"urls": ["/wide", "/items"]}))
    kinds = {o["kind"] for o in first["observations"]}
    assert {"axe_violation", "missing_header", "horizontal_overflow", "broken_image"} <= kinds and "visual_diff" not in kinds
    assert first["metrics"]["/items"]["ttfb_ms"] is not None and first["metrics"]["/items"]["inp_ms"] is None
    shots = {m.data["viewport"]: k for k, (m, _) in lab.api.stored.items()
             if m.data.get("baseline_candidate") and m.data["url"].endswith("/items")}
    same = {f"{lab.base}/items|1280x800": shots["1280x800"]}
    assert not audit(lab.make(Operation.BROWSER_AUDIT, {"urls": ["/items"], "checks": ["visual"], "baselines": same}))["observations"]
    other = {f"{lab.base}/wide|1280x800": shots["1280x800"]}
    changed = audit(lab.make(Operation.BROWSER_AUDIT, {"urls": ["/wide"], "checks": ["visual"], "baselines": other}))
    assert [o["kind"] for o in changed["observations"]] == ["visual_diff"]
