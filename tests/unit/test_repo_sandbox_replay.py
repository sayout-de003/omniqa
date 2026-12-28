"""Plans for the compiled languages, their reports, and the replay of a scenario through a stand-in for `docker exec`."""

import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest
from omniqa_contracts.enums import TestCategory
from omniqa_contracts.protocol import Account, JobPolicy, NetworkPolicy, ReplayTarget
from omniqa_contracts.scenario import Assertion, HttpRequest, ScenarioSpec, Step
from omniqa_worker.redact import Redactor
from omniqa_worker.sandbox.plan import NoTestSuite, make_plan
from omniqa_worker.sandbox.replay import NotReplayed, replay, unsupported
from omniqa_worker.sandbox.results import Suite, parse_cargo, parse_go, parse_trx


def write(root, files):
    for path, text in files.items():
        p = root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


@pytest.mark.parametrize(("files", "image", "report", "part"), [
    ({"pom.xml": "<project>junit-jupiter</project>", "src/main/java/A.java": "class A {}"}, "maven:", "junit-files", "-o"),
    ({"build.gradle.kts": ""}, "gradle:", "junit-files", "--offline"),
    ({"go.mod": "module x\n"}, "golang:", "go", "-json"),
    ({"Cargo.toml": '[package]\nname="x"\n[[bin]]\nname="t"\npath="src/bin/t.rs"\n'}, "rust:", "cargo", "--offline"),
    ({"composer.json": '{"require-dev": {"phpunit/phpunit": "^11"}}', "package.json": "{}"}, "composer:", "junit", "vendor/bin/phpunit"),
    ({"T/T.csproj": '<PackageReference Include="Microsoft.NET.Test.Sdk" />'}, "mcr.microsoft.com/dotnet/sdk:", "trx", "T/T.csproj"),
])
def test_every_language_has_a_pinned_plan_without_project_source(tmp_path, files, image, report, part):
    write(tmp_path, files | {"secret_source.txt": "x"})
    p = make_plan(tmp_path)
    assert p.image.startswith(image) and "@sha256:" in p.image and p.report == report
    assert part in " ".join(p.test) and p.install and p.registries
    assert "secret_source.txt" not in p.install_files and not any("class A" in t for t in p.install_files.values())


def test_plan_details(tmp_path):
    write(tmp_path, {"Cargo.toml": '[package]\nname="x"\nbuild="b.rs"\n[lib]\npath="lib/l.rs"\n'})
    files = make_plan(tmp_path).install_files
    assert {"b.rs", "lib/l.rs", "src/lib.rs"} <= files.keys()
    write(tmp_path, {"Cargo.toml": '[package]\nname="x"\nbuild="../../evil.rs"\n'})
    with pytest.raises(NoTestSuite, match="outside"):
        make_plan(tmp_path)
    write(tmp_path, {"go.mod": "module x\n"})
    assert make_plan(tmp_path, ["go", "test", "./pkg"]).test[-3:] == ["test", "-json", "./pkg"]


def test_a_project_without_tests_can_still_be_started(tmp_path):
    write(tmp_path, {"package.json": '{"scripts": {}, "dependencies": {"express": "5"}}'})
    with pytest.raises(NoTestSuite, match="no test command"):
        make_plan(tmp_path)
    p = make_plan(tmp_path, need_tests=False)
    assert p.test == [] and p.install


def test_go_cargo_and_trx_reports():
    s = Suite()
    events = [{"Action": "output", "Package": "a", "Test": "TestX", "Output": "want 1"}, {"Action": "fail", "Package": "a", "Test": "TestX"},
              {"Action": "pass", "Package": "a", "Test": "TestY"}, {"Action": "fail", "Package": "a"}, {"Action": "fail", "Package": "broken"}]
    parse_go("\n".join([*map(json.dumps, events), "garbage", "[1]"]).encode(), s)
    assert (s.failed, s.passed, s.messages["a::TestX"]) == ({"a::TestX", "broken"}, {"a::TestY"}, "want 1")

    c = Suite()
    parse_cargo("     Running unittests src/lib.rs (target/debug/deps/x-1)\ntest t::a ... ok\ntest t::b ... FAILED\ntest t::c ... ignored\n"
                "\nfailures:\n\n---- t::b stdout ----\nboom\n\nfailures:\n    t::b\n   Doc-tests x\ntest src/lib.rs - f (line 3) ... ok\n", c)
    assert c.failed == {"src/lib.rs::t::b"} and c.skipped == {"src/lib.rs::t::c"} and c.messages["src/lib.rs::t::b"] == "boom"
    assert len(c.passed) == 2

    t = Suite()
    parse_trx(b'<TestRun xmlns="http://m/2010"><Results><UnitTestResult testId="1" testName="N.C.A" outcome="Passed"/>'
              b'<UnitTestResult testId="2" testName="B" outcome="Failed"><Output><ErrorInfo><Message>no</Message></ErrorInfo></Output></UnitTestResult>'
              b'</Results><TestDefinitions><UnitTest id="1"><TestMethod className="N.C"/></UnitTest><UnitTest id="2"><TestMethod className="N.C"/>'
              b'</UnitTest></TestDefinitions></TestRun>', t)
    assert (t.passed, t.failed, t.messages) == ({"N.C.A"}, {"N.C.B"}, {"N.C.B": "no"})


# ---------------------------------------------------------------- replay
PIPE = """
import socket, sys, threading, os
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
def up():
    while d := os.read(0, 65536): s.sendall(d)
    os._exit(0)
threading.Thread(target=up, daemon=True).start()
while d := s.recv(65536): os.write(1, d)
os._exit(0)
"""


class Box:
    """The application is a small server in this process; `docker exec` is a small program that pipes to it."""

    def __init__(self, status):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(b"hello")

            def log_message(self, *a): ...

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.alive, self.removed, self.setup = True, [], 0

    def run(self, *a, **k):
        assert k["network"] == "none"
        return self.setup, "setup output"

    def start(self, image, argv, *, mounts, cwd, env):
        self.env = env
        return "app"

    def running(self, name):
        return self.alive

    def logs(self, name):
        return "app log"

    def remove(self, name):
        self.removed.append(name)
        self.server.shutdown()
        self.server.server_close()

    def connect(self, name, port):
        return subprocess.Popen([sys.executable, "-c", PIPE, str(self.port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)


def target(adapter="api", **kw):
    step = Step(title="Read", do=HttpRequest(method="GET", url="/x"), assertions=[Assertion(kind="http_status", number=200)])
    spec = ScenarioSpec(key="k", title="t", category=TestCategory.FUNCTIONAL, adapter=adapter, steps=[step], destructive=True)
    return ReplayTarget(start_command=["run"], port=18181, scenario=spec, **kw)


@pytest.fixture
def ctx():
    c = SimpleNamespace(
        uploads=[], accounts=[Account(role="user", username="u", password="p", login_url="https://real.example/login?x=1")],
        policy=JobPolicy(network=NetworkPolicy(allowed_hosts=["github.com"])), proxy=None, proxy_url="", redactor=Redactor([], []),
        check_cancelled=lambda: None, remaining_seconds=lambda: 100.0, event=lambda *a, **k: None, meter=lambda *a: None, evidence_ids=[])
    c.account = lambda role: next((a for a in c.accounts if a.role == role), None)
    c.upload = lambda type, data, mime, label="", scenario_execution_id=None, extra=None: c.uploads.append((label, scenario_execution_id)) or "ev"
    c.upload_json = lambda type, value, label="", **k: c.upload(type, "", "", label, **k)
    return c


PLAN = SimpleNamespace(image="i", env={"PATH": "/bin"})


@pytest.mark.parametrize(("status", "expected"), [(500, "failed"), (200, "passed")])
def test_the_scenario_runs_against_the_application_in_the_sandbox(ctx, status, expected):
    box = Box(status)
    r = replay(ctx, box, PLAN, "v", "d", target(environment={"MODE": "test"}), "without the patch")
    assert r.status == expected and box.removed == ["app"] and box.env == {"PATH": "/bin", "MODE": "test"}
    assert ("Application output, without the patch", None) in ctx.uploads
    assert ctx.policy.network.allowed_hosts == ["github.com"] and ctx.proxy is None  # the job's own policy is unchanged


def test_what_cannot_be_started_is_said_and_cleaned_up(ctx, monkeypatch):
    box = Box(200)
    box.setup = 2
    with pytest.raises(NotReplayed, match="exit code 2"):
        replay(ctx, box, PLAN, "v", "d", target(setup_commands=[["make"]]), "with the patch")
    box = Box(200)
    box.alive = False
    box.server.shutdown()
    box.connect = lambda *a: subprocess.Popen(["true"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    with pytest.raises(NotReplayed, match="stopped before it answered"):
        replay(ctx, box, PLAN, "v", "d", target(), "with the patch")
    assert box.removed == ["app"]
    assert "desktop" in unsupported(target("desktop")) and unsupported(target()) is None
