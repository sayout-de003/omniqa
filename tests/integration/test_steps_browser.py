"""Several visitors, simultaneous requests, connections, faults and personas in a real browser. CI only."""

import http.server
import json
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import Account, Job, JobPolicy, LeasedJob, NetworkPolicy
from omniqa_worker.api_engine import execute_scenario as run_api
from omniqa_worker.browser.runner import execute_scenario as run_browser
from omniqa_worker.config import WorkerConfig
from omniqa_worker.errors import JobCancelled
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.runtime import JobContext

pytestmark = pytest.mark.browser

SHOP = """<h1>Shop</h1><p id=stock>In stock: {stock}</p><p id=price>1.234,50 €</p>
<button id=buy>Buy</button><button id=frail>Quick buy</button><p id=msg role=status></p><script>
buy.onclick = async () => { msg.textContent = ''; try { const r = await fetch('/api/orders', { method: 'POST' });
  if (!r.ok) throw new Error(); const o = await r.json(); msg.textContent = 'Ordered number ' + o.id; } catch { msg.textContent = 'Sorry, please try again'; } };
frail.onclick = async () => { const o = await (await fetch('/api/orders', { method: 'POST' })).json(); msg.textContent = 'Ordered number ' + o.id; };
addEventListener('offline', () => { msg.textContent = 'You are offline'; });</script>"""
KEYS = """<h1>Keys</h1><a href="/me">My page</a><label>Name <input id=name value=old></label>
<label>Size <select id=size><option value=s>Small</option><option value=m>Medium</option><option value=l>Large</option></select></label>
<label><input type=checkbox id=agree> Agree</label><span onclick="out.textContent = 'mouse'">Mouse only</span>
<button onclick="out.textContent = [document.querySelector('#name').value, size.value, agree.checked].join(' ')">Done</button><p id=out></p>"""


class Site(http.server.BaseHTTPRequestHandler):
    lock = threading.Lock()

    @property
    def user(self):
        cookies = dict(c.strip().split("=", 1) for c in self.headers.get("Cookie", "").split(";") if "=" in c)
        return cookies.get("user")

    def reply(self, status, body=b"", kind="text/html; charset=utf-8", **headers):
        self.send_response(status)
        for k, v in {"Content-Type": kind, "Content-Length": str(len(body)), **{k.replace("_", "-"): v for k, v in headers.items()}}.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def page(self, body):
        self.reply(200, f"<!doctype html><html lang=de><meta name=viewport content='width=device-width'><title>Steps</title><body>{body}</body></html>".encode())

    def json(self, value, status=200):
        self.reply(status, json.dumps(value).encode(), "application/json")

    def do_GET(self):
        lab, path = self.server.lab, urlsplit(self.path).path
        lab.log.append(("GET", path, self.user))
        if path == "/login":
            self.page("<form method=post action=/login><label>Email <input type=email name=email></label>"
                      "<label>Password <input type=password name=password></label><button>Sign in</button></form>")
        elif path == "/me":
            self.page(f"<h1>Hello {self.user or 'stranger'}</h1>" + ("<a href=/logout>Sign out</a>" if self.user else ""))
        elif path == "/logout":
            self.reply(303, Location="/me", Set_Cookie="user=; Path=/; Max-Age=0")
        elif path == "/shop":
            self.page(SHOP.replace("{stock}", str(lab.stock)))
        elif path == "/keys":
            self.page(KEYS)
        elif path == "/form":
            self.page("<form method=post action=/form><label>Text <input name=text></label><button>Save</button></form>")
        elif path == "/size":
            self.page("<h1 id=h></h1><script>h.textContent = innerWidth + ' ' + ('ontouchstart' in window)</script>"
                      "<button ontouchstart=\"h.textContent = 'touched'\">Press</button>")
        elif path == "/api/meet":  # answers only when five requests are here at the same time
            try:
                lab.meeting.wait(5)
                self.json({"ok": True})
            except threading.BrokenBarrierError:
                self.json({"ok": False}, 409)
        elif path == "/broken":
            self.reply(500, b"broken")
        else:
            self.reply(404, b"nothing")

    def do_POST(self):
        lab = self.server.lab
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        lab.log.append(("POST", self.path, self.user))
        if self.path == "/login":
            form = parse_qs(body)
            if form.get("password") == ["S3cret!pw"]:
                self.reply(303, Location="/me", Set_Cookie=f"user={form['email'][0].split('@')[0]}; Path=/")
            else:
                self.page("<p role=alert>Wrong</p><form><input type=password></form>")
        elif self.path == "/api/orders":
            with self.lock:
                lab.stock -= 1
                self.json({"id": 100 - lab.stock} if lab.stock >= 0 else {"error": "sold out"}, 201 if lab.stock >= 0 else 409)
        elif self.path == "/form":
            time.sleep(0.6)
            self.page("<h1>Saved</h1>")
        else:
            self.reply(404)

    def log_message(self, *_):
        pass


class FakeApi:
    def __init__(self):
        self.stored: list[tuple] = []

    def upload(self, _job, meta, data):
        self.stored.append((meta, data))
        return SimpleNamespace(evidence_id=f"ev{len(self.stored)}")

    def events(self, *_):
        pass


@pytest.fixture
def lab(tmp_path):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.lab = out = SimpleNamespace(log=[], stock=5, meeting=threading.Barrier(5), api=FakeApi())
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port, proxies = server.server_address[1], []

    def run(steps, adapter="browser", policy=None, before=None, **spec):
        network = NetworkPolicy(allowed_hosts=[f"127.0.0.1:{port}"], allow_private=True, requests_per_second=200)
        api = adapter == "api"
        job = Job(job_id="j", idempotency_key="k", organization_id="o", project_id="p", run_id="r", trace_id="t",
                  operation=Operation.API_EXECUTE_SCENARIO if api else Operation.BROWSER_EXECUTE_SCENARIO,
                  input={"base_url": f"http://127.0.0.1:{port}", "scenario_execution_id": "e1", "scenario": {
                      "key": "k", "title": "t", "category": "functional", "adapter": adapter, "steps": steps, **spec}},
                  policy=JobPolicy(network=network, budget={"timeout_seconds": 120}, **(policy or {})))
        leased = LeasedJob.model_validate({"job": job.model_dump(), "lease_id": "l", "execution_token": "x",
                                           "lease_expires_at": "2099-01-01T00:00:00Z", "accounts": []})
        leased.accounts = [Account(role=r, username=f"{n}@example.com", password="S3cret!pw", login_url="/login")
                           for r, n in (("member", "ana"), ("admin", "bob"))]
        proxy = FilteringProxy(network).__enter__()
        proxies.append(proxy)
        ctx = JobContext(leased, out.api, WorkerConfig(chromium_sandbox=False), tmp_path, proxy)
        if before:
            before(ctx)
        return (run_api if api else run_browser)(ctx)

    out.run = run
    yield out
    for p in proxies:
        p.__exit__()
    server.shutdown()


def do(action, *checks, **kw):
    return {"title": action, "do": {"action": action, **kw}, "assertions": [{"kind": c} if isinstance(c, str) else c for c in checks]}


def go(url, *checks):
    return do("navigate", *checks, url=url)


def click(name, *checks, role="button"):
    return do("click", *checks, target={"role": role, "name": name})


def reads(value):
    return {"kind": "text_visible", "value": value}


def holds(text):
    return {"kind": "expression", "expression": text}


def session(name, *checks, **kw):
    return do("use_session", *checks, name=name, **kw)


def fault(answer, **kw):
    return do("fault", url_pattern="/api/orders", answer=answer, **kw)


def evidence(lab, kind):
    return [json.loads(data) for meta, data in lab.api.stored if str(meta.type) == kind]


def posts(lab, path):
    return sum(x[:2] == ("POST", path) for x in lab.log)


# ---------------------------------------------------------------- visitors
def test_visitors_have_their_own_sign_in(lab):
    r = lab.run([go("/me", reads("Hello ana")), session("boss", role="admin"), go("/me", reads("Hello bob")),
                 session("guest"), go("/me", reads("Hello stranger")), session("main", reads("Hello ana")), go("/me", reads("Hello ana")),
                 session("boss", reads("Hello bob"), {"kind": "url_matches", "value": "/me$"})], user_role="member")
    assert r["status"] == "passed", r["summary"]
    assert {x.get("session") for x in evidence(lab, "network_log")[-1]["requests"]} == {"main", "boss", "guest"}


def test_a_second_tab_shares_the_sign_in_and_goes_stale(lab):
    r = lab.run([go("/me", reads("Hello ana")), session("tab", same_user_tab=True), go("/me", reads("Hello ana")),
                 click("Sign out", reads("Hello stranger"), role="link"), session("main", reads("Hello ana")),
                 go("/me", reads("Hello stranger"))], user_role="member")
    assert r["status"] == "passed", r["summary"]


def test_checks_on_errors_look_at_every_visitor(lab):
    r = lab.run([session("other"), go("/broken"), session("main", "no_server_error")])
    assert r["status"] == "failed" and r["failed_requests"][0]["route"] == "/broken"


def test_a_role_without_an_account_blocks(lab):
    r = lab.run([session("x", role="auditor") | {"optional": True}, go("/me")])
    assert (r["status"], r["failure_classification"], r["steps"][1]["status"]) == ("blocked", "environment_failure", "skipped")


def test_cancelling_closes_every_visitor(lab):
    def before(ctx):
        normal = ctx.event

        def event(kind, message, **data):
            normal(kind, message, **data)
            if kind == "session.opened":
                ctx.cancel("The run was cancelled")

        ctx.event = event

    with pytest.raises(JobCancelled):
        lab.run([go("/me"), session("other"), go("/me")], before=before)


# ---------------------------------------------------------------- at the same moment
@pytest.mark.parametrize("adapter", ["browser", "api"])
def test_requests_really_arrive_together(lab, adapter):
    ask = {"action": "http_request", "method": "GET", "url": "/api/meet"}
    r = lab.run([do("together", {"kind": "count_success", "number": 5}, {"kind": "json_path", "expression": "ok", "value": True},
                    requests=[{**ask, "repeat": 4}, ask])], adapter=adapter)
    assert r["status"] == "passed", r["summary"]


def test_together_uses_the_visitors_and_other_roles(lab):
    lab.stock = 1
    buy = {"action": "http_request", "method": "POST", "url": "/api/orders"}
    r = lab.run([go("/shop"), do("together", {"kind": "count_success", "number": 1}, {"kind": "same_status_all", "one_of": [201, 409]},
                                 requests=[buy, {**buy, "auth_role": "admin"}])], user_role="member")
    assert r["status"] == "passed", r["summary"]
    assert {x[2] for x in lab.log if x[1] == "/api/orders"} == {"ana", "bob"}


# ---------------------------------------------------------------- captured values
def test_numbers_on_the_page_are_compared(lab):
    stock = {"source": "number", "expression": "#stock"}
    r = lab.run([go("/shop"), do("extract", var="before", **stock), click("Buy", reads("Ordered number")), go("/shop"),
                 do("extract", holds("after == before - 1"), var="after", **stock),
                 do("extract", holds("price == 1234.5"), var="price", source="number", expression="#price")])
    assert r["status"] == "passed", r["summary"]


# ---------------------------------------------------------------- connection and faults
def test_a_slow_and_a_lost_connection(lab):
    r = lab.run([go("/shop"), do("conditions", network="slow"), click("Buy", reads("Ordered number")),
                 do("conditions", reads("You are offline"), network="offline"), click("Buy", reads("Sorry")),
                 do("conditions", network="normal"), click("Buy", reads("Ordered number"), "no_server_error")])
    assert r["status"] == "passed", r["summary"]
    assert posts(lab, "/api/orders") == 2


def test_a_page_that_the_scenario_itself_prevented_is_no_outage(lab):
    r = lab.run([go("/shop"), do("conditions", network="offline"), go("/me")])
    assert (r["status"], r["failure_classification"]) == ("blocked", "test_defect") and "offline" in r["summary"]


@pytest.mark.parametrize("answer", ["error_500", "error_503", "malformed", "empty", "dropped"])
def test_an_injected_fault_is_shown_and_never_blamed_on_the_application(lab, answer):
    r = lab.run([go("/shop"), fault(answer), click("Buy", reads("Sorry"), "no_server_error"), click("Buy", reads("Ordered number"))])
    assert r["status"] == "passed", r["summary"]
    assert r["failed_requests"] == [] and posts(lab, "/api/orders") == 1
    noted = evidence(lab, "network_log")[-1]["injected"]
    assert [(x["answer"], x["route"], x["reached_application"]) for x in noted] == [(answer, "/api/orders", False)]
    assert r["environment"]["injected"] == f"POST /api/orders: {answer}"


def test_an_answer_lost_after_sending_still_reaches_the_application(lab):
    r = lab.run([go("/shop"), fault("after_send"), click("Buy", reads("Sorry"), "no_server_error")])
    assert r["status"] == "passed", r["summary"]
    noted = evidence(lab, "network_log")[-1]["injected"][0]
    assert posts(lab, "/api/orders") == 1 and noted["reached_application"] and noted["application_status"] == 201


def test_observe_mode_comes_before_every_fault(lab):
    lab.run([go("/shop"), fault("after_send"), click("Buy")], policy={"autonomy": "observe"})
    assert posts(lab, "/api/orders") == 0


def test_a_script_error_after_a_fault_is_not_evidence(lab):
    r = lab.run([go("/shop"), fault("malformed"), click("Quick buy", "no_console_error")])
    assert r["status"] == "blocked" and r["console_errors"] == []


def test_a_fault_that_nothing_met_was_not_tested(lab):
    r = lab.run([go("/shop"), do("fault", url_pattern="/api/other", answer="empty"), click("Buy", reads("Ordered number"))])
    assert (r["status"], r["failure_classification"]) == ("blocked", "test_defect") and "/api/other" in r["summary"]


def test_a_fault_stays_inside_the_allowed_hosts(lab):
    r = lab.run([do("fault", url_pattern="https://elsewhere.example/api", answer="empty"), go("/shop")])
    assert (r["status"], r["failure_classification"]) == ("blocked", "policy_blocked")


# ---------------------------------------------------------------- personas
def test_a_phone_has_a_small_touch_screen(lab):
    r = lab.run([go("/size", reads("390 true")), click("Press", reads("touched"))], persona="mobile")
    assert r["status"] == "passed", r["summary"]
    assert (r["environment"]["persona"], r["environment"]["viewport"]) == ("mobile", "390x844")


def test_an_impatient_visitor_sends_a_form_twice(lab):
    steps = [go("/form"), do("fill", target={"label": "Text"}, value="x"), click("Save", reads("Saved"))]
    lab.run(steps)
    assert posts(lab, "/form") == 1
    lab.run(steps, persona="impatient")
    assert posts(lab, "/form") == 3
    lab.run([go("/shop"), click("Buy")], persona="impatient")
    assert posts(lab, "/api/orders") == 1  # not a form


def test_the_keyboard_alone_is_enough(lab):
    r = lab.run([go("/keys"), do("fill", target={"label": "Name"}, value="Ana"), do("select", target={"label": "Size"}, value="l"),
                 do("set_checked", target={"label": "Agree"}), click("Done", reads("Ana l true")), click("My page", reads("Hello"), role="link")],
                persona="keyboard")
    assert r["status"] == "passed", r["summary"]


def test_what_the_keyboard_does_not_reach_blocks_and_does_not_fail(lab):
    r = lab.run([go("/keys"), do("click", target={"text": "Mouse only"})], persona="keyboard")
    assert (r["status"], r["failure_classification"]) == ("blocked", "test_defect") and "cannot be reached with the keyboard" in r["summary"]


def test_a_slow_connection_still_passes_and_other_personas_change_nothing(lab):
    for persona in ("low_bandwidth", "experienced"):
        r = lab.run([go("/shop"), click("Buy", reads("Ordered number"))], persona=persona)
        assert r["status"] == "passed" and r["environment"]["persona"] == persona, r["summary"]
