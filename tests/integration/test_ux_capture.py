"""What the browser records for the UX review, and above all what it must not do. CI only: starts a real browser."""

import http.server
import json
import threading
from types import SimpleNamespace

import pytest
from omniqa.modules.ux.heuristics import review
from omniqa.modules.ux.screens import Screen
from omniqa_contracts.enums import Autonomy, EvidenceType, Operation
from omniqa_contracts.protocol import Job, JobPolicy, LeasedJob, NetworkPolicy
from omniqa_contracts.quality import UxCapture
from omniqa_worker.browser.audit import audit
from omniqa_worker.config import WorkerConfig
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.runtime import JobContext
from test_worker_browser import FakeApi, Site

pytestmark = pytest.mark.browser
STYLE = """<style>body{font:16px sans-serif;margin:20px}button,a.b{background:#1a56db;color:#fff;border:0;padding:10px 16px;min-height:44px}
  .quiet{background:none;color:#222;border:1px solid #888}nav a{display:inline-block;padding:12px}input{padding:10px}</style>"""
GOOD = STYLE + """nonav<nav><a href="/good" aria-current=page>Orders</a><a href="/people">People</a></nav><main><h1>New order</h1>
  <form id=f novalidate method=post action=/save><div><label>Title * <input name=title id=t required></label><p id=msg></p></div>
  <p><label>Note <input name=note></label></p><button>Save order</button> <a class=quiet href="/people">Cancel</a></form></main>
  <script>f.onsubmit = e => { if (!t.value) { e.preventDefault(); msg.textContent = 'Enter a title.'; t.setAttribute('aria-invalid', 'true'); t.focus(); } }</script>"""
BAD = STYLE + """nonav<main><h1>Things</h1><div id=cookie-banner><button>Click here</button></div>
  <form id=f novalidate method=post action=/save><input name=title id=t required placeholder=Title><input name=note placeholder=Note><button>Submit</button></form>
  <script>f.onsubmit = e => { if (!t.value) e.preventDefault(); }</script>
  <div id=card style="cursor:pointer">Yearly plan</div><p>TypeError: total is not a function</p><a href="/x">Click here</a>
  <p><button onclick="fetch('/wipe',{method:'POST'})">Delete all things</button></p></main>"""
NATIVE = STYLE + """nonav<main><h1>Join</h1><form method=post action=/save><label>Email <input name=email type=email required></label><button>Join</button></form></main>"""
LAX = STYLE + """nonav<main><h1>Lax</h1><form method=post action=/save><label>Title <input name=title aria-required=true></label><button>Save</button></form></main>"""
ASKS = STYLE + """nonav<main><h1>Asks</h1><button onclick="if(confirm('Really?'))fetch('/wipe',{method:'POST'})">Delete thing</button></main>"""


class Pages(Site):
    log: list = []

    def do_GET(self):
        path = self.path.split("?")[0]
        self.log.append(("GET", path))
        body = {"/good": GOOD, "/bad": BAD, "/native": NATIVE, "/lax": LAX, "/asks": ASKS}.get(path)
        self.page(body or "nonav<h1>Not found</h1>", 200 if body else 404)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.log.append(("POST", self.path))
        self.page("nonav<h1>Saved</h1>")


@pytest.fixture
def look(tmp_path):
    Pages.log = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    api, proxies = FakeApi(), []

    def run(path, **policy) -> dict[int, UxCapture]:
        """Audits one page and returns its captures by width."""
        api.stored.clear()
        network = NetworkPolicy(allowed_hosts=[f"127.0.0.1:{port}"], allow_private=True, requests_per_second=200)
        base = f"http://127.0.0.1:{port}"
        job = Job(job_id="j", idempotency_key="k", organization_id="o", project_id="p", run_id="r", operation=Operation.BROWSER_AUDIT, trace_id="t",
                  input={"base_url": base, "urls": [base + path], "checks": ["ux"]},
                  policy=JobPolicy(network=network, budget={"timeout_seconds": 100, "max_actions": 60}, **policy))
        leased = LeasedJob.model_validate({"job": job.model_dump(), "lease_id": "l", "execution_token": "x", "lease_expires_at": "2099-01-01T00:00:00Z", "accounts": []})
        proxy = FilteringProxy(network).__enter__()
        proxies.append(proxy)
        out = audit(JobContext(leased, api, WorkerConfig(chromium_sandbox=False), tmp_path, proxy))
        assert out["skipped"] == [] and out["complete"]
        found = [UxCapture.model_validate_json(data) for meta, data in api.stored.values() if meta.type == EvidenceType.UX_CAPTURE]
        return {c.viewport[0]: c for c in found}

    yield SimpleNamespace(run=run, api=api, posts=lambda: [p for m, p in Pages.log if m == "POST"])
    for p in proxies:
        p.__exit__()
    server.shutdown()


def outcome(c, kind):
    return {i.kind: i.outcome for i in c.interactions}.get(kind)


def rules(captures):
    return {i.rule.key for i in review([Screen(c, "ev") for c in captures.values()])}


def by_name(c, name):
    return next(e for e in c.elements if e.name == name)


def test_a_capture_holds_what_a_visitor_sees(look):
    found = look.run("/good")
    assert set(found) == {1280, 390}
    c = found[1280]
    title = next(e for e in c.elements if e.required)
    save = by_name(c, "Save order")
    assert title.label.startswith("Title") and title.marked == "required" and not title.filled
    assert save.style["background"] == "#1a56db" and save.style["surface"] == "#ffffff" and save.contrast > 4.5 and save.form == title.form
    assert by_name(c, "Orders").current and by_name(c, "Orders").landmark == "navigation" and by_name(c, "People").href == "/people"
    assert c.headings == [(1, "New order")] and c.screenshot_evidence_id in look.api.stored
    assert not c.opaque and not c.truncated and not found[390].interactions  # used once, not once per size


def test_a_good_form_answers_beside_the_field_and_gives_no_finding(look):
    found = look.run("/good")
    (i,) = [x for x in found[1280].interactions if x.kind == "empty_submit"]
    title = next(e for e in found[1280].elements if e.required)
    assert (i.outcome, i.focus_ref, i.invalid_refs) == ("messages", title.ref, [title.ref])
    assert [(m.text, m.ref) for m in i.messages] == [("Enter a title.", title.ref)]
    assert rules(found) == set() and look.posts() == []


def test_a_bad_page_is_recognised_and_the_cookie_banner_is_not(look):
    found = look.run("/bad", allow_destructive=True)
    c = found[1280]
    assert outcome(c, "empty_submit") == "silent" and outcome(c, "click") == "silent" and outcome(c, "destructive") == "unconfirmed"
    assert {"refused_silently", "looks_clickable", "destructive_unconfirmed", "technical_text", "vague_link", "placeholder_only", "generic_submit"} <= rules(found)
    assert len([e for e in c.elements if e.name == "Click here"]) == 1
    assert look.posts() == []  # the request of the destructive button was held back


def test_a_question_before_deleting_is_noticed(look):
    assert outcome(look.run("/asks", allow_destructive=True)[1280], "destructive") == "confirmed"
    assert look.posts() == []


def test_without_permission_nothing_destructive_is_pressed(look):
    c = look.run("/bad")[1280]
    assert outcome(c, "destructive") is None and any("destructive" in x for x in c.not_checked)
    assert look.posts() == []


@pytest.mark.parametrize("policy", [{"autonomy": Autonomy.OBSERVE}, {"is_production": True}], ids=["observe", "production"])
def test_observing_changes_nothing(look, policy):
    for path in ("/lax", "/bad", "/good", "/asks"):
        c = look.run(path, **policy)[1280]
        assert c.interactions == [], path
        assert c.not_checked, path
    assert outcome(look.run("/native", **policy)[1280], "empty_submit") == "native"  # the browser itself stops this one
    assert look.posts() == []


def test_captures_never_hold_what_was_typed(look, monkeypatch):
    monkeypatch.setitem(globals(), "NATIVE", NATIVE.replace("required>", 'required value="ana@example.com">'))
    c = look.run("/native")[1280]
    assert next(e for e in c.elements if e.label).filled
    assert "ana@example.com" not in json.dumps(c.model_dump(mode="json"))
