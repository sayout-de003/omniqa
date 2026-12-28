"""The sandbox must not run code when nothing limits it."""

import json
import subprocess

import pytest
from omniqa_worker.sandbox.docker import DockerSandbox, SandboxUnavailable


def box(monkeypatch, info, code=0):
    monkeypatch.setattr("omniqa_worker.sandbox.docker.shutil.which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr(DockerSandbox, "_cli", lambda self, *a, **k: subprocess.CompletedProcess(a, code, json.dumps(info).encode(), b""))
    return DockerSandbox(lambda: None)


LIMITS = {"ServerVersion": "29.0.0", "MemoryLimit": True, "PidsLimit": True, "CpuCfsQuota": True}


def test_limits_are_set_when_docker_supports_them(monkeypatch):
    with box(monkeypatch, LIMITS) as b:
        assert {"--memory", "--pids-limit", "--cpus"} <= set(b._limits("x"))


@pytest.mark.parametrize("missing", ["MemoryLimit", "PidsLimit", "CpuCfsQuota"])
def test_without_limits_nothing_runs_unless_the_operator_says_who_limits(monkeypatch, missing):
    monkeypatch.delenv("OMNIQA_SANDBOX_OUTER_LIMITS", raising=False)
    with pytest.raises(SandboxUnavailable, match="cannot limit"):
        box(monkeypatch, LIMITS | {missing: False}).__enter__()
    monkeypatch.setenv("OMNIQA_SANDBOX_OUTER_LIMITS", "1")
    with box(monkeypatch, LIMITS | {missing: False}) as b:
        args = b._limits("x")
        assert "--memory" not in args and "--read-only" in args and "no-new-privileges" in args
        assert "limits on the daemon" in b.description


def test_a_client_without_a_server_is_not_docker(monkeypatch):
    with pytest.raises(SandboxUnavailable, match="not running"):
        box(monkeypatch, {"ServerErrors": ["Cannot connect"]}).__enter__()
