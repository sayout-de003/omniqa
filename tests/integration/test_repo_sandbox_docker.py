"""Runs real containers. In CI a missing Docker is a failure, not a skip."""

import os
import shutil
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import (
    JobPolicy,
    NetworkPolicy,
    RepairVerifyInput,
    ReplayTarget,
    RepositorySource,
)
from omniqa_contracts.scenario import Assertion, HttpRequest, ScenarioSpec, Step
from omniqa_worker.redact import Redactor
from omniqa_worker.sandbox.docker import DockerSandbox, SandboxUnavailable
from omniqa_worker.sandbox.handler import verify_repair

docker = [pytest.mark.timeout(900), pytest.mark.skipif(
    not os.environ.get("CI") and shutil.which("docker") is None, reason="Docker is not installed")]
IMAGE = "python:3.12-slim"
FIX = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
TESTS = "from calc import add\ndef test_add():\n    assert add(2, 2) == 4\ndef test_zero():\n    assert add(0, 0) == 0\n"


def context(root, workdir, patch):
    ctx = SimpleNamespace(
        input=RepairVerifyInput(source=RepositorySource(local_path=str(root)), patch=patch), workdir=workdir,
        proxy_url="", usage={}, uploads=[], check_cancelled=lambda: None, remaining_seconds=lambda: 600.0,
        event=lambda *a, **k: None, allow_local_path=lambda p: root)
    ctx.meter = lambda k, v: ctx.usage.update({k: v})
    ctx.upload = lambda type, data, mime, label="", **k: ctx.uploads.append((label, data)) or "ev_1"
    return ctx


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "test_calc.py").write_text(TESTS)
    return root


def test_without_docker_the_job_fails_and_nothing_runs(project, tmp_path, monkeypatch):
    monkeypatch.setattr("omniqa_worker.sandbox.docker.shutil.which", lambda _n: None)
    monkeypatch.setattr("omniqa_worker.sandbox.handler.open_source", lambda *a: pytest.fail("fetched customer code"))
    with pytest.raises(SandboxUnavailable):
        verify_repair(context(project, tmp_path / "w", FIX))


@pytest.mark.usefixtures("project")
class TestContainers:
    pytestmark = docker

    def test_a_good_patch_fixes_the_failing_test(self, project, tmp_path):
        ctx = context(project, tmp_path / "w", FIX)
        r = verify_repair(ctx)
        assert r["patch_applied"] and r["error"] is None
        assert r["fixed"] == ["test_calc::test_add"] and r["new_failures"] == []
        assert (r["baseline"]["failed"], r["patched"]["failed"], r["patched"]["passed"]) == (1, 0, 2)
        assert "a - b" in (project / "calc.py").read_text()  # the source itself is untouched
        assert ctx.usage["sandbox_seconds"] > 0 and len(ctx.uploads) == 2

    def test_a_patch_that_breaks_or_deletes_tests_is_exposed(self, project, tmp_path):
        patch = FIX.replace("return a + b", "return 1") + \
            "--- a/test_calc.py\n+++ b/test_calc.py\n@@ -1,5 +1,3 @@\n from calc import add\n-def test_add():\n" \
            "-    assert add(2, 2) == 4\n def test_zero():\n     assert add(0, 0) == 0\n"
        r = verify_repair(context(project, tmp_path / "w", patch))
        assert r["new_failures"] == ["test_calc::test_zero"] and r["fixed"] == []
        assert r["patched"]["missing_tests"] == ["test_calc::test_add"]
        assert r["patched"]["warnings"] == ["test_calc.py: removes 1 assertion(s)"]

    def test_code_is_confined(self, tmp_path):
        probe = """
import os, socket
def attempt(name, f):
    try:
        f(); print(name, "ALLOWED")
    except OSError as e:
        print(name, "denied")
print("uid", os.getuid())
attempt("rootfs", lambda: open("/etc/x", "w"))
attempt("network", lambda: socket.create_connection(("1.1.1.1", 53), 3))
attempt("metadata", lambda: socket.create_connection(("169.254.169.254", 80), 3))
attempt("setuid", lambda: os.setuid(0))
print("docker.sock", os.path.exists("/var/run/docker.sock"))
print("caps", [l.split()[1] for l in open("/proc/self/status") if l.startswith("CapEff")])
print("env", sorted(k for k in os.environ if "OMNIQA" in k or "TOKEN" in k))
"""
        with DockerSandbox(lambda: None) as box:
            box.pull(IMAGE)
            v = box.volume(IMAGE, {"probe.py": probe}, folder="src")
            code, out = box.run(IMAGE, ["python", "/work/src/probe.py"], mounts={v: "/work"}, cwd="/work/src", env={},
                                network="none", timeout=60)
        assert code == 0, out
        assert "ALLOWED" not in out
        for line in ("uid 10001", "docker.sock False", "caps ['0000000000000000']", "env []"):
            assert line in out

    def test_timeouts_and_fork_bombs_end_and_everything_is_removed(self):
        with DockerSandbox(lambda: None, pids=32) as box:
            box.pull(IMAGE)
            v = box.volume(IMAGE, {"x": ""}, folder="src")
            code, _ = box.run(IMAGE, ["sleep", "600"], mounts={v: "/work"}, cwd="/work", env={}, network="none", timeout=3)
            assert code is None
            fork = "import os\ntry:\n    for _ in range(500):\n        if os.fork() == 0:\n            import time; time.sleep(5); os._exit(0)\nexcept OSError:\n    print('limited', flush=True)\n    os._exit(0)"
            _, out = box.run(IMAGE, ["python", "-c", fork], mounts={v: "/work"}, cwd="/work", env={}, network="none", timeout=60)
            assert "limited" in out
        left = box._cli("ps", "-a", "-q", "--filter", f"name={box.id}").stdout
        assert left == b"" and box._cli("volume", "ls", "-q", "--filter", f"name={box.id}").stdout == b""

    def test_the_install_stage_reaches_the_registry_and_nothing_else(self):
        script = ("import urllib.request as u, urllib.error as e, socket\n"
                  "print('pypi', u.urlopen('https://pypi.org/simple/pip/', timeout=30).status)\n"
                  "for name, f in (('other', lambda: u.urlopen('https://example.com', timeout=10)),\n"
                  "                ('direct', lambda: socket.create_connection(('1.1.1.1', 443), 5))):\n"
                  "    try:\n        f(); print(name, 'ALLOWED')\n    except OSError:\n        print(name, 'denied')\n")
        with DockerSandbox(lambda: None) as box:
            box.pull(IMAGE)
            v = box.volume(IMAGE, {"x": ""}, folder="in")
            net, env = box.registry_network(("pypi.org",))
            code, out = box.run(IMAGE, ["python", "-c", script], mounts={v: "/deps"}, cwd="/deps", env=env, network=net, timeout=90)
        assert code == 0 and "pypi 200" in out and "ALLOWED" not in out, out


POM = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion><groupId>x</groupId><artifactId>calc</artifactId>
<version>1</version><properties><maven.compiler.release>21</maven.compiler.release></properties>
<dependencies><dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId><version>5.11.4</version><scope>test</scope>
</dependency></dependencies><build><plugins><plugin><artifactId>maven-surefire-plugin</artifactId><version>3.5.2</version></plugin></plugins></build>
</project>"""
GRADLE = """plugins { id 'java' }
repositories { mavenCentral() }
dependencies { testImplementation 'org.junit.jupiter:junit-jupiter:5.11.4'; testRuntimeOnly 'org.junit.platform:junit-platform-launcher' }
test { useJUnitPlatform() }
"""
JAVA = {"src/main/java/Calc.java": "class Calc {\n  static int add(int a, int b) {\n    return a - b;\n  }\n}\n",
        "src/test/java/CalcTest.java": "import org.junit.jupiter.api.*;\nclass CalcTest {\n  @Test void adds() { Assertions.assertEquals(4, Calc.add(2, 2)); }\n"
                                       "  @Test void zero() { Assertions.assertEquals(0, Calc.add(0, 0)); }\n}\n"}
CSPROJ = """<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net10.0</TargetFramework></PropertyGroup><ItemGroup>
<PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.12.0" /><PackageReference Include="xunit" Version="2.9.3" />
<PackageReference Include="xunit.runner.visualstudio" Version="2.8.2" /></ItemGroup></Project>"""
LANGUAGES = {
    "maven": ({"pom.xml": POM, **JAVA}, "src/main/java/Calc.java"),
    "gradle": ({"build.gradle": GRADLE, "settings.gradle": "rootProject.name = 'calc'\n", **JAVA}, "src/main/java/Calc.java"),
    "go": ({"go.mod": "module calc\n\ngo 1.23\n", "calc.go": "package calc\n\nfunc Add(a, b int) int {\n\treturn a - b\n}\n",
            "calc_test.go": "package calc\n\nimport \"testing\"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(2, 2) != 4 {\n\t\tt.Fatal(\"wrong\")\n\t}\n}\n"
                            "\nfunc TestZero(t *testing.T) {\n\tif Add(0, 0) != 0 {\n\t\tt.Fatal(\"wrong\")\n\t}\n}\n"}, "calc.go"),
    "rust": ({"Cargo.toml": '[package]\nname = "calc"\nversion = "0.1.0"\nedition = "2021"\n',
              "src/lib.rs": "pub fn add(a: i32, b: i32) -> i32 {\n    a - b\n}\n\n#[cfg(test)]\nmod tests {\n    #[test]\n    fn adds() { assert_eq!(super::add(2, 2), 4); }\n"
                            "    #[test]\n    fn zero() { assert_eq!(super::add(0, 0), 0); }\n}\n"}, "src/lib.rs"),
    "php": ({"composer.json": '{"require-dev": {"phpunit/phpunit": "^11"}, "autoload": {"files": ["calc.php"]}}',
             "phpunit.xml": '<phpunit bootstrap="vendor/autoload.php"><testsuites><testsuite name="t"><directory>tests</directory></testsuite></testsuites></phpunit>',
             "calc.php": "<?php\nfunction add($a, $b) {\n    return $a - $b;\n}\n",
             "tests/CalcTest.php": "<?php\nclass CalcTest extends PHPUnit\\Framework\\TestCase {\n    function testAdd() { $this->assertSame(4, add(2, 2)); }\n"
                                   "    function testZero() { $this->assertSame(0, add(0, 0)); }\n}\n"}, "calc.php"),
    "dotnet": ({"Calc.csproj": CSPROJ, "Calc.cs": "public static class Calc {\n  public static int Add(int a, int b) {\n    return a - b;\n  }\n}\n",
                "CalcTest.cs": "public class CalcTest {\n  [Xunit.Fact] public void Adds() => Xunit.Assert.Equal(4, Calc.Add(2, 2));\n"
                               "  [Xunit.Fact] public void Zero() => Xunit.Assert.Equal(0, Calc.Add(0, 0));\n}\n"}, "Calc.cs"),
}


def write(root, files):
    root.mkdir()
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)


def one_line_patch(path, text, old, new):
    lines = text.splitlines()
    n = next(i for i, line in enumerate(lines) if old in line)
    return f"--- a/{path}\n+++ b/{path}\n@@ -{n + 1} +{n + 1} @@\n-{lines[n]}\n+{lines[n].replace(old, new)}\n"


@pytest.mark.parametrize("language", LANGUAGES)
class TestLanguages:
    pytestmark = docker

    def test_a_fix_is_seen_by_the_projects_own_tests(self, language, tmp_path):
        files, path = LANGUAGES[language]
        write(tmp_path / "project", files)
        old = "$a - $b" if language == "php" else "a - b"
        ctx = context(tmp_path / "project", tmp_path / "w", one_line_patch(path, files[path], old, old.replace("-", "+")))
        r = verify_repair(ctx)
        logs = "\n".join(f"== {label}\n{str(data)[-3000:]}" for label, data in ctx.uploads)
        assert r["error"] is None, (r["error"], logs)
        assert (r["baseline"]["passed"], r["baseline"]["failed"], r["patched"]["passed"], r["patched"]["failed"]) == (1, 1, 2, 0), logs
        assert len(r["fixed"]) == 1 and r["new_failures"] == [] and r["patched"]["missing_tests"] == []


SERVER = """import http.server, os, socket
from calc import add
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            socket.create_connection(("1.1.1.1", 53), 2)
            net = "ALLOWED"
        except OSError:
            net = "denied"
        body = f'{{"sum": {add(2, 2)}, "network": "{net}", "mode": "{os.environ["MODE"]}"}}'.encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)
http.server.ThreadingHTTPServer(("127.0.0.1", 8123), H).serve_forever()
"""


class TestReplay:
    pytestmark = docker

    def replay(self, project, tmp_path, **target):
        (project / "server.py").write_text(SERVER)
        ctx = context(project, tmp_path / "w", FIX)
        checks = [Assertion(kind="json_path", expression=p, value=v) for p, v in (("$.network", "denied"), ("$.mode", "sandbox"), ("$.sum", 4))]
        spec = ScenarioSpec(key="sum", title="Sum", category="functional", adapter="api",
                            steps=[Step(title="Read the sum", do=HttpRequest(method="GET", url="/"), assertions=checks)])
        ctx.input.replay = ReplayTarget(**{"start_command": ["python", "server.py"], "port": 8123, "scenario": spec, "environment": {"MODE": "sandbox"}} | target)
        ctx.accounts, ctx.policy, ctx.proxy, ctx.redactor, ctx.evidence_ids = [], JobPolicy(network=NetworkPolicy(allowed_hosts=[])), None, Redactor([], []), []
        ctx.account = lambda role: None
        ctx.upload_json = lambda type, value, label="", **k: ctx.upload(type, value, "", label)
        return verify_repair(ctx), ctx

    def test_the_failure_is_repeated_and_gone_with_the_patch(self, project, tmp_path):
        r, ctx = self.replay(project, tmp_path)
        assert r["replay_note"] == "", ctx.uploads
        before, after = r["replay_before"], r["replay"]
        assert (before["status"], after["status"]) == ("failed", "passed")
        assert [a["passed"] for a in before["assertions"]] == [True, True, False]  # started without network, with its environment
        assert r["fixed"] == ["test_calc::test_add"]

    def test_an_application_that_does_not_start_is_said(self, project, tmp_path):
        r, ctx = self.replay(project, tmp_path, start_command=["python", "missing.py"])
        assert r["replay"] is None and "stopped before it answered" in r["replay_note"]
        assert r["fixed"] == ["test_calc::test_add"]
        assert any("missing.py" in str(data) for label, data in ctx.uploads if label.startswith("Application output"))
