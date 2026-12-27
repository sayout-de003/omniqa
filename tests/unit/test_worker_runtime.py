import hashlib
import json
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from omniqa_contracts.enums import EvidenceType, Operation
from omniqa_worker import runtime
from omniqa_worker.config import WorkerConfig
from omniqa_worker.errors import PolicyBlocked, TestDefect
from omniqa_worker.runtime import Worker


class FakeControlPlane:
    def __init__(self):
        self.done, self.events, self.evidence = [], [], []
        self.beat = {"cancel": False, "pause": False}
        self.beat_status, self.upload_failures, self.leases = 200, 0, 1

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, request.read()
        soon = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
        if path.endswith("/lease"):
            assert request.headers["authorization"] == "Bearer worker-token"
            if not self.leases:
                return httpx.Response(204)
            self.leases -= 1
            return httpx.Response(200, json={
                "lease_id": "l1", "lease_expires_at": soon, "heartbeat_seconds": 1, "execution_token": "exec",
                "accounts": [{"role": "user", "username": "ana@example.com", "password": "S3cret!pw"}],
                "job": {"job_id": "j1", "idempotency_key": "k", "organization_id": "o", "project_id": "p", "run_id": "r",
                        "operation": "connection.check", "input": {"base_url": "http://app.test"}, "trace_id": "t",
                        "policy": {"network": {"allowed_hosts": ["app.test"]}, "budget": {"timeout_seconds": 20}}}})
        assert request.headers["authorization"] == "Bearer exec"
        if path.endswith("/heartbeat"):
            return httpx.Response(self.beat_status, json={**self.beat, "lease_expires_at": soon})
        if path.endswith("/events"):
            self.events += json.loads(body)
            return httpx.Response(204)
        if path.endswith("/evidence"):
            if self.upload_failures:
                self.upload_failures -= 1
                return httpx.Response(503)
            self.evidence.append(body)
            return httpx.Response(200, json={"evidence_id": f"ev{len(self.evidence)}", "size": 1,
                                             "sha256": json.loads(body.split(b"\r\n\r\n")[1].split(b"\r\n")[0])["sha256"]})
        self.done.append(json.loads(body))
        return httpx.Response(200, json={})


@pytest.fixture
def plane():
    return FakeControlPlane()


def run(plane, monkeypatch, handler):
    monkeypatch.setitem(runtime.HANDLERS, Operation.CONNECTION_CHECK, handler)
    worker = Worker(WorkerConfig(token="worker-token"), httpx.MockTransport(plane))
    worker.run_once()
    return worker


def test_a_job_reports_output_events_evidence_and_no_secrets(plane, monkeypatch):
    plane.upload_failures = 1

    def handler(ctx):
        ctx.event("log", "typed S3cret!pw", who="ana@example.com")
        ctx.upload(EvidenceType.CONSOLE_LOG, "password is S3cret!pw", "text/plain", "log")
        return {"detail": "S3cret!pw"}

    run(plane, monkeypatch, handler)
    result = plane.done[0]
    assert result["ok"] and result["lease_id"] == "l1" and result["evidence_ids"] == ["ev1"]
    assert hashlib.sha256(b"password is [redacted]").hexdigest().encode() in plane.evidence[0]
    everything = json.dumps(plane.done + plane.events).encode() + b"".join(plane.evidence)
    assert b"S3cret" not in everything and b"ana@" not in everything


@pytest.mark.parametrize(("error", "classification", "retryable"), [
    (PolicyBlocked("no"), "policy_blocked", False), (TestDefect("no"), "test_defect", False),
    (KeyError("S3cret!pw"), "infrastructure_failure", True)])
def test_errors_are_classified_and_never_called_application_failures(plane, monkeypatch, error, classification, retryable):
    def handler(ctx):
        raise error

    run(plane, monkeypatch, handler)
    r = plane.done[0]
    assert (r["ok"], r["failure_classification"], r["retryable"]) == (False, classification, retryable)
    assert "S3cret" not in r["error"]


def busy(ctx):
    for _ in range(200):
        ctx.check_cancelled()
        time.sleep(0.05)
    return {}


def test_cancellation_reaches_the_handler(plane, monkeypatch):
    plane.beat["cancel"] = True
    run(plane, monkeypatch, busy)
    assert plane.done[0]["failure_classification"] == "cancelled"


def test_nothing_is_reported_after_the_lease_is_lost(plane, monkeypatch):
    plane.beat_status = 409
    run(plane, monkeypatch, busy)
    assert plane.done == []


def test_pause_stops_the_clock(plane, monkeypatch):
    plane.beat["pause"] = True
    threading.Timer(3, lambda: plane.beat.update(pause=False)).start()

    def handler(ctx):
        time.sleep(1.5)
        left = ctx.remaining_seconds()
        ctx.check_cancelled()
        return {"lost": left - ctx.remaining_seconds()}

    run(plane, monkeypatch, handler)
    assert plane.done[0]["output"]["lost"] < 0.5


def test_shutdown_makes_the_job_retryable(plane, monkeypatch):
    monkeypatch.setitem(runtime.HANDLERS, Operation.CONNECTION_CHECK, busy)
    worker = Worker(WorkerConfig(token="worker-token", shutdown_grace_seconds=0.5), httpx.MockTransport(plane))
    threading.Timer(1, worker.stop).start()
    worker.run_forever()
    assert plane.done[0]["retryable"] and plane.done[0]["failure_classification"] == "infrastructure_failure"


def test_local_paths_are_confined(plane, monkeypatch, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "link").symlink_to("/etc")
    seen = {}

    def handler(ctx):
        ctx.config.local_paths = [shared]
        seen["ok"] = ctx.allow_local_path(str(shared))
        for bad in ("/etc", str(shared / "link"), str(shared / "..")):
            with pytest.raises(PolicyBlocked):
                ctx.allow_local_path(bad)
        return {}

    run(plane, monkeypatch, handler)
    assert plane.done[0]["ok"] and seen["ok"] == shared.resolve()
