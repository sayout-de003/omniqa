"""Runs real containers. In CI a missing Docker is a failure, not a skip."""

import os
import shutil
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import RepairVerifyInput, RepositorySource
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
