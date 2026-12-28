"""Tracing shared by the control plane and the workers.

Records already carry a `trace_id` (tr_...). The OpenTelemetry trace id is derived from it, so every process that works
on a run writes to the same trace without extra coordination, and the trace can be found from the id shown in OmniQA.

Without an endpoint nothing is recorded or sent. Only the attributes in ATTRIBUTES leave the process: a span can hold
neither a secret nor a full URL, also when a library adds one.
"""

import hashlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

ATTRIBUTES = frozenset({
    "omniqa.trace_id", "omniqa.run_id", "omniqa.job_id", "omniqa.operation", "omniqa.attempt", "omniqa.outcome",
    "omniqa.request_id", "omniqa.worker_version", "omniqa.purpose",
    "http.request.method", "http.route", "http.response.status_code", "server.address", "server.port", "error.type",
    "temporalWorkflowID", "temporalRunID", "temporalActivityID",
})
_propagator = TraceContextTextMapPropagator()
_provider: Any = None


def enabled() -> bool:
    return _provider is not None


def setup(service: str, endpoint: str, version: str = "") -> bool:
    """Export over OTLP/HTTP to `endpoint`, for example http://collector:4318. Empty = off. The exporter also honours
    the standard OTEL_EXPORTER_OTLP_HEADERS variable."""
    if not endpoint or enabled():
        return enabled()
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    url = endpoint.rstrip("/")
    install(service, OTLPSpanExporter(endpoint=url if url.endswith("/v1/traces") else url + "/v1/traces"), version)
    return True


def install(service: str, exporter: Any, version: str = "", *, batch: bool = True) -> None:
    global _provider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service, "service.version": version}))
    provider.add_span_processor((BatchSpanProcessor if batch else SimpleSpanProcessor)(SafeExporter(exporter)))
    _provider = provider


def shutdown() -> None:
    """Send what is still waiting. Call when the process ends."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
        _provider = None


def tracer() -> trace.Tracer:
    return _provider.get_tracer("omniqa") if _provider is not None else trace.NoOpTracer()


class SafeExporter:
    """The last step before a span leaves: drops events, error messages and every attribute that is not listed."""

    def __init__(self, inner: Any):
        self.inner = inner

    def export(self, spans: Sequence[Any]) -> Any:
        return self.inner.export([_clean(s) for s in spans])

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


def _clean(s: Any) -> Any:
    from opentelemetry.sdk.trace import ReadableSpan

    return ReadableSpan(
        name=s.name.split("?", 1)[0][:200], context=s.context, parent=s.parent, resource=s.resource,
        attributes={k: v for k, v in (s.attributes or {}).items() if k in ATTRIBUTES},
        links=[Link(x.context) for x in s.links], kind=s.kind, status=Status(s.status.status_code),
        start_time=s.start_time, end_time=s.end_time, instrumentation_scope=s.instrumentation_scope)


# ---------------------------------------------------------------- one trace per run
def context_of(trace_id: str) -> Context:
    """The remote parent that all spans of one `trace_id` share."""
    digest = hashlib.sha256(b"omniqa/trace/" + trace_id.encode()).digest()
    parent = SpanContext(int.from_bytes(digest[:16]) or 1, int.from_bytes(digest[16:24]) or 1, is_remote=True,
                         trace_flags=TraceFlags(TraceFlags.SAMPLED))
    return trace.set_span_in_context(trace.NonRecordingSpan(parent), Context())


def otel_id(trace_id: str) -> str:
    """The id to search for in the tracing system."""
    return trace.format_trace_id(trace.get_current_span(context_of(trace_id)).get_span_context().trace_id)


@contextmanager
def span(name: str, *, trace_id: str | None = None, parent: Context | None = None, kind: SpanKind = SpanKind.INTERNAL,
         start_time: int | None = None, **attributes: Any) -> Iterator[trace.Span]:
    """A span in the trace of `trace_id`, else under `parent` or the current span. Attribute names use `_` for `.`:
    `omniqa_run_id`. A span that moves to another trace is linked to the one it came from."""
    links = []
    if trace_id:
        here = trace.get_current_span().get_span_context()
        run = context_of(trace_id)
        same = here.is_valid and here.trace_id == trace.get_current_span(run).get_span_context().trace_id
        if not same:
            parent = run
            links = [Link(here)] if here.is_valid else []
        attributes["omniqa_trace_id"] = trace_id
    with tracer().start_as_current_span(name, context=parent, kind=kind, links=links, start_time=start_time,
                                        attributes=_named(attributes), record_exception=False,
                                        set_status_on_exception=False) as s:
        try:
            yield s
        except BaseException as e:
            s.set_attribute("error.type", type(e).__name__)
            s.set_status(Status(StatusCode.ERROR))
            raise


_NAMES = {a.replace(".", "_"): a for a in ATTRIBUTES}


def _named(attributes: Mapping[str, Any]) -> dict[str, Any]:
    return {_NAMES[k]: v for k, v in attributes.items() if v is not None}


def annotate(s: trace.Span, **attributes: Any) -> None:
    s.set_attributes(_named(attributes))


@contextmanager
def outgoing(method: str, host: str, route: str = "") -> Iterator[trace.Span]:
    """A request to another system. `route` must not hold ids or a query string."""
    with span(f"{method} {route or host}", kind=SpanKind.CLIENT, http_request_method=method, server_address=host,
              http_route=route or None) as s:
        yield s


def finished(s: trace.Span, status: int) -> None:
    s.set_attribute("http.response.status_code", status)
    if status >= 500:
        s.set_status(Status(StatusCode.ERROR))


def headers() -> dict[str, str]:
    """`traceparent` of the current span. For our own services only: never send it to a tested application."""
    out: dict[str, str] = {}
    _propagator.inject(out)
    return out


def from_headers(h: Mapping[str, str]) -> Context | None:
    value = h.get("traceparent")
    return _propagator.extract({"traceparent": value}, Context()) if value else None
