import re

import httpx
import pytest
from fastapi.testclient import TestClient
from omniqa.core import metrics
from omniqa.core.app import create_app
from omniqa_contracts import tracing
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY


@pytest.fixture
def spans():
    memory = InMemorySpanExporter()
    tracing.install("test", memory, batch=False)
    yield memory
    tracing.shutdown()


def test_all_processes_of_a_run_share_one_trace(spans):
    with tracing.span("api"):
        with tracing.span("run.start", trace_id="tr_1"):
            sent = tracing.headers()
    with tracing.span("job", trace_id="tr_1"), tracing.outgoing("GET", "app.example.com", "/items/{id}") as s:
        tracing.finished(s, 503)
    with tracing.span("server side", parent=tracing.from_headers(sent)):
        pass
    by_name = {s.name: s for s in spans.get_finished_spans()}
    run = int(tracing.otel_id("tr_1"), 16)
    assert {n for n, s in by_name.items() if s.context.trace_id == run} == {
        "run.start", "job", "GET /items/{id}", "server side"}
    assert by_name["run.start"].links[0].context.trace_id == by_name["api"].context.trace_id  # joined by a link
    assert not by_name["GET /items/{id}"].status.is_ok


def test_a_span_cannot_carry_a_secret(spans):
    with pytest.raises(ValueError, match="password"), tracing.span("GET /x?token=abc") as s:
        s.set_attribute("url.full", "https://example.com/?token=abc")
        s.add_event("log", {"password": "S3cret"})
        s.record_exception(RuntimeError("S3cret"))
        raise ValueError("password S3cret")
    [sent] = spans.get_finished_spans()
    assert (sent.name, dict(sent.attributes), len(sent.events), sent.status.description) == (
        "GET /x", {"error.type": "ValueError"}, 0, None)


def test_nothing_is_recorded_without_an_endpoint():
    assert tracing.setup("test", "") is False
    with tracing.span("quiet", trace_id="tr_1"):
        assert not tracing.enabled()


def test_requests_are_measured_by_route_and_never_by_address(spans):
    client = TestClient(create_app())
    assert client.get("/api/v1/projects/proj_secret1/reports?q=private").status_code == 401
    assert client.get("/healthz").status_code == 200
    [span] = [s for s in spans.get_finished_spans() if s.kind.name == "SERVER"]  # probes are not traced
    assert span.name == "GET /api/v1/projects/{project_id}/reports"
    assert span.attributes["http.response.status_code"] == 401
    assert "proj_secret1" not in str(span.to_json()) and "private" not in str(span.to_json())
    count = REGISTRY.get_sample_value("omniqa_http_seconds_count", {
        "method": "GET", "route": "/api/v1/projects/{project_id}/reports", "status": "401"})
    assert count >= 1


def test_only_workers_can_continue_a_trace(spans):
    client = TestClient(create_app())
    with tracing.span("caller", trace_id="tr_9"):
        headers = tracing.headers()
    spans.clear()
    client.get("/api/v1/auth/me", headers=headers)
    client.post("/internal/v1/jobs/x/complete", headers=headers)
    run = int(tracing.otel_id("tr_9"), 16)
    assert {s.name.split()[1]: s.context.trace_id == run for s in spans.get_finished_spans()} == {
        "/api/v1/auth/me": False, "/internal/v1/jobs/{job_id}/complete": True}


def test_metrics_have_their_own_address_and_not_the_api_port(monkeypatch):
    assert TestClient(create_app()).get("/metrics").status_code == 404
    monkeypatch.setattr(metrics.get_settings(), "metrics_bind", "127.0.0.1:0")
    seen = {}
    real = metrics.start_http_server

    def start(port, host):
        server, thread = real(port, host)
        seen["port"] = server.server_port
        return server, thread

    monkeypatch.setattr(metrics, "start_http_server", start)
    monkeypatch.setattr(metrics, "system_session", lambda: (_ for _ in ()).throw(RuntimeError("database down")))
    stop = metrics.serve(queue=True)
    try:
        body = httpx.get(f"http://127.0.0.1:{seen['port']}/metrics", trust_env=False).text
    finally:
        stop()
    assert re.search(r"^omniqa_job_dispatch_seconds", body, re.M) or "omniqa_job_dispatch_seconds" in body


def test_a_job_and_its_traffic_are_in_the_trace_of_the_run(spans, tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from omniqa_contracts.enums import Operation
    from omniqa_worker import runtime

    seen = []

    def plane(request):
        if request.url.path.endswith("/lease"):
            return httpx.Response(200, json={
                "lease_id": "l", "lease_expires_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
                "execution_token": "exec", "job": {
                    "job_id": "job_1", "idempotency_key": "k", "organization_id": "o", "project_id": "p", "run_id": "run_1",
                    "operation": "connection.check", "input": {"base_url": "http://app.test"}, "trace_id": "tr_7",
                    "policy": {"network": {"allowed_hosts": ["app.test"]}}}})
        seen.append(request.headers.get("traceparent"))
        return httpx.Response(200, json={})

    def handler(ctx):
        with httpx.Client(proxy=ctx.proxy_url, trust_env=False) as c:
            assert c.get("http://other.test/reset/token123?email=ana@example.com").status_code == 403
        return {}

    monkeypatch.setitem(runtime.HANDLERS, Operation.CONNECTION_CHECK, handler)
    health = tmp_path / "alive"
    runtime.Worker(runtime.WorkerConfig(token="t", health_file=health), httpx.MockTransport(plane)).run_once()
    assert health.exists()
    by_name = {s.name: s for s in spans.get_finished_spans()}
    assert {f"{s.context.trace_id:032x}" for s in by_name.values()} == {tracing.otel_id("tr_7")} == {seen[-1].split("-")[1]}
    assert by_name["GET other.test"].attributes["omniqa.outcome"] == "blocked"
    assert by_name["job.run"].attributes["omniqa.outcome"] == "ok"
    assert "token123" not in str([s.to_json() for s in by_name.values()])
