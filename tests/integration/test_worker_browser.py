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
    notes: list = []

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
        elif path == "/team":
            self.page("""nonav<h1>Team</h1><form method=post action=/team><label>Role <select name=role><option>staff</option>
              <option selected>manager</option></select></label><label>Plan <select name=plan><option value="">Choose</option><option>basic</option></select></label>
              <label>Email <input type=email name=email value="ana@example.com"></label><label>Note <input name=note></label>
              <label><input type=radio name=shift value=day>Day</label><label><input type=radio name=shift value=night checked>Night</label>
              <button>Save</button></form>""")
        elif path == "/wide":
            self.page('<h1>Wide</h1><div style="width:3000px">wide</div><img src=data:, width=9 height=9><input>')
        elif path == "/tools":
            self.page("""nonav<h1>Tools</h1><p id=out></p><script>const say = t => { out.textContent = t }</script>
              <button oncontextmenu="say('menu');return false">Right</button><button ondblclick="say('double')">Double</button>
              <div id=a draggable=true style="width:80px;height:30px" ondragstart="event.dataTransfer.setData('text','x')">Card</div>
              <div id=b style="width:200px;height:80px" ondragover="event.preventDefault()" ondrop="event.preventDefault();say('dropped')">Bin</div>
              <a href="/file" download>Get file</a><button onclick="window.print()">Print</button>
              <button onclick="navigator.clipboard?.writeText('x')">Copy</button><button onclick="window.open('/items')">New window</button>""")
        elif path == "/file":
            self.reply(200, b"a,b", {"Content-Type": "text/csv", "Content-Disposition": 'attachment; filename="report.csv"'})
        elif path == "/keys":
            self.page("""nonav<h1>Keys</h1><style>.plain:focus{outline:none}</style><button class=plain>Plain</button>
              <span onclick="1">Mouse only</span><textarea aria-label=Trap onkeydown="if(event.key!='x')event.preventDefault()"></textarea>
              <button>After the trap</button>""")
        elif path == "/theme":
            self.page("""nonav<h1>Theme</h1><style>body{background:#fff;color:#111}@media(prefers-color-scheme:dark){body{background:#111;color:#222}}
              @keyframes m{to{transform:translateX(200px)}}#mv{width:60px;height:20px;background:red;animation:m 1s infinite alternate}
              .o{position:absolute;top:150px;left:20px}</style><div id=mv></div><div id=card>Card text</div>
              <p class=o>First text here</p><p class=o>Other text here</p>""")
        elif path == "/expired":
            self.reply(303, headers={"Location": "/login"})
        elif path == "/ff":
            self.page("nonav<h1 id=h></h1><script>h.textContent = navigator.userAgent.includes('Firefox') ? 'Broken' : 'Fine'</script>")
        elif path == "/notes":
            rows = "".join(f"<li>{n}</li>" for n in type(self).notes)
            self.page(f"nonav<h1>Notes</h1><ul>{rows}</ul><form method=post action=/notes><label>Text <input name=text></label><button>Add</button></form>")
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
        elif self.path == "/team":
            self.log.append(("TEAM", parse_qs(body)))
            self.page("<h1>Saved</h1>")
        elif self.path == "/notes":
            self.notes.insert(0, parse_qs(body)["text"][0])
            self.reply(303, headers={"Location": "/notes"})
        elif self.path == "/graphql":
            schema = {"queryType": {"name": "Query"}, "mutationType": None, "types": [{"kind": "OBJECT", "name": "Query", "fields": []}]}
            self.reply(200, json.dumps({"data": {"__schema": schema}}).encode(), {"Content-Type": "application/json"})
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
    Site.log, Site.notes = [], []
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


def test_exploring_keeps_what_a_form_already_holds(lab):
    discover(lab.make(Operation.BROWSER_DISCOVER, {"mode": "targeted", "focus_urls": ["/team"]}))
    sent = next(x for kind, x in lab.log if kind == "TEAM")
    assert sent["role"] == ["manager"] and sent["email"] == ["ana@example.com"] and sent["shift"] == ["night"]
    assert sent["plan"] == ["basic"] and sent["note"][0].startswith("QA ")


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


# ---------------------------------------------------------------- more gestures, downloads, records
def reads(value):
    return {"kind": "text_visible", "value": value}


def test_other_buttons_double_click_and_drag(lab):
    r = execute(lab, [go("/tools"), click("Right", reads("menu"), button="right"), click("Double", reads("double"), double=True),
                      step({"action": "drag", "target": {"css": "#a"}, "to": {"css": "#b"}}, reads("dropped"))])
    assert r["status"] == "passed", r["summary"]


def test_download_is_kept_and_a_missing_one_is_blocked(lab):
    get = {"action": "download", "target": {"role": "link", "name": "Get file"}}
    r = execute(lab, [go("/tools"), step(get, {"kind": "file_downloaded", "value": r"report\.csv"}, {"kind": "file_downloaded", "op": "gt", "number": 2})])
    assert r["status"] == "passed", r["summary"]
    assert any(data == b"a,b" for _, data in lab.api.stored.values())
    r = execute(lab, [go("/tools"), step({"action": "download", "target": {"role": "button", "name": "Double"}})])
    assert (r["status"], r["failure_classification"]) == ("blocked", "test_defect")


def test_a_mobile_step_is_blocked_in_the_browser(lab):
    r = execute(lab, [go("/tools"), step({"action": "swipe", "direction": "up"})])
    assert (r["status"], r["failure_classification"]) == ("blocked", "test_defect")


@pytest.mark.parametrize("name", ["Print", "Copy", "New window"])
def test_effects_outside_the_page_are_a_reaction(lab, name):
    r = execute(lab, [go("/tools"), click(name, "state_changed")])
    assert r["status"] == "passed", r["summary"]


def test_a_saved_record_is_found_and_a_missing_one_is_not(lab):
    save = [go("/notes"), step({"action": "fill", "target": {"label": "Text"}, "value": "Milk {{unique}}"}),
            click("Add", {"kind": "submit_accepted", "target": {"role": "button", "name": "Add"}})]
    find = {"action": "find_record", "text": "Milk {{unique}}", "list_url": "/notes", "field_name": "text", "field_label": "Text"}
    r = execute(lab, [*save, step(find, "record_found")])
    assert r["status"] == "passed", r["summary"]
    r = execute(lab, [*save, step({**find, "text": "Never saved {{unique}}"}, "record_found")])
    assert r["status"] != "passed"


def test_a_session_that_ends_at_once_is_not_a_defect(lab):
    r = execute(lab, [go("/expired", reads("Expired"))], user_role="member")
    assert r["status"] == "blocked" and r["failure_classification"] != "application_failure"


# ---------------------------------------------------------------- keyboard, themes, components
def kinds_of(out):
    return {o["kind"]: o for o in out["observations"]}


def test_keyboard_audit(lab):
    found = kinds_of(audit(lab.make(Operation.BROWSER_AUDIT, {"urls": ["/keys"], "checks": ["accessibility"]})))
    assert "focus_trap" in found and found["focus_trap"]["data"]["wcag"] == ["wcag212"]
    assert found["focus_not_visible"]["data"]["oracle"] == "heuristic"
    clean = kinds_of(audit(lab.make(Operation.BROWSER_AUDIT, {"urls": ["/items"], "checks": ["accessibility"]})))
    assert not {"focus_trap", "keyboard_unreachable", "focus_not_visible"} & clean.keys()


def test_components_themes_motion_and_overlap(lab):
    given = {"urls": ["/theme"], "checks": ["accessibility", "layout", "visual"], "components": ["#card"], "color_schemes": ["light", "dark"], "reduced_motion": True}
    out = audit(lab.make(Operation.BROWSER_AUDIT, given))
    found = kinds_of(out)
    assert "overlap" in found and "motion_not_reduced" in found
    assert any(o["data"].get("theme") == "dark" for o in out["observations"] if o["kind"] == "axe_violation")
    views = {m.data["viewport"] for m, _ in lab.api.stored.values() if m.data.get("baseline_candidate")}
    assert any(v.endswith(";dark") for v in views) and any(";c-" in v for v in views) and "1280x800" in views


# ---------------------------------------------------------------- exploration modes and GraphQL
def test_guided_exploration_stays_near_its_pages(lab):
    b = bundle_of(lab, discover(lab.make(Operation.BROWSER_DISCOVER, {"mode": "guided", "focus_urls": ["/items"]})))
    assert "/items" in {p["route"] for p in b["pages"]} and ("GET", "/api/crash") not in lab.log


def test_targeted_exploration_leaves_other_pages_alone(lab):
    b = bundle_of(lab, discover(lab.make(Operation.BROWSER_DISCOVER, {"mode": "targeted", "focus_urls": ["/items"]})))
    assert {p["route"] for p in b["pages"]} <= {"/items", "/items/{id}"}


def test_graphql_schema_is_read(lab):
    b = bundle_of(lab, discover(lab.make(Operation.BROWSER_DISCOVER, {"graphql_url": f"{lab.base}/graphql"})))
    assert b["graphql"]["queryType"]["name"] == "Query" and b["graphql_url"].endswith("/graphql")


def test_another_browser(lab):
    def run(browser):
        return run_browser(lab.make(Operation.BROWSER_EXECUTE_SCENARIO, scenario([go("/ff", reads("Fine"))]) | {"browser": browser}))

    assert run(None)["status"] == run("webkit")["status"] == "passed"
    r = run("firefox")
    assert (r["status"], r["environment"]["browser"]) == ("failed", "firefox")


def test_a_person_watches_and_takes_over(lab):
    from omniqa_contracts.protocol import LiveInput, LiveReply
    from omniqa_worker.browser.session import BrowserSession

    ctx = lab.make(Operation.BROWSER_DISCOVER, {}, autonomy="observe")
    frames = []
    ctx.live._send = lambda f: frames.append(f) or LiveReply(watch=True, held=False)
    with BrowserSession(ctx, lab.base) as s:
        ctx.live.watch(True)
        s.goto("/login")
        for _ in range(20):
            ctx.check_cancelled()
            s.page.wait_for_timeout(50)
        frame = ctx.live._frame
        assert frame and frame.data and frame.control and frame.url.endswith("/login")
        assert frame.mime_type == "image/jpeg"  # the screencast, not the single picture that stands in for it

        box = s.page.locator("input[type=email]").bounding_box()
        x, y = (box["x"] + 5) / s.viewport[0], (box["y"] + 5) / s.viewport[1]
        posts = len([e for e in lab.log if e[0] == "POST"])
        ctx.live._held.set()
        ctx.live._inputs.extend([LiveInput(kind="click", x=x, y=y), LiveInput(kind="text", text="ana@example.com"),
                                 LiveInput(kind="key", text="Enter"), LiveInput(kind="goto", text="https://elsewhere.example.org/")])
        assert ctx.live.act()
        # Observe mode binds a person as well, and so do the allowed hosts.
        assert len([e for e in lab.log if e[0] == "POST"]) == posts
        assert "elsewhere" not in s.page.url
        s.goto("/login")
        ctx.live._inputs.extend([LiveInput(kind="click", x=x, y=y), LiveInput(kind="text", text="ana")])
        ctx.live.act()
        assert s.page.locator("input[type=email]").input_value() == "ana"
        # The test goes on while the form that a person sent is still on its way.
        for _ in range(10):
            ctx.live._inputs.extend([LiveInput(kind="click", x=x, y=y), LiveInput(kind="key", text="Enter")])
            ctx.live.act()
            s.goto("/login")
            assert s.page.url.endswith("/login") and s.page.locator("input[type=email]").count() == 1
    assert ctx.live.stage is None
