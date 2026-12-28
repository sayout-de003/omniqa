"""FastAPI application. Every omniqa.modules.<name>.router that defines `router` is mounted under /api/v1;
one that also defines `internal_router` gets it under /internal/v1."""

import importlib
import importlib.util
import pkgutil
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from omniqa_contracts import tracing
from opentelemetry.trace import SpanKind
from sqlalchemy import text

from .. import modules
from . import metrics
from .config import get_settings
from .errors import AppError
from .ids import new_id
from .tenancy import app_engine

log = structlog.get_logger()
# Asked every few seconds by probes and idle workers. A lease that hands out a job gets its own span.
UNTRACED = {"/healthz", "/readyz", "/internal/v1/jobs/lease"}


def _error(request: Request, status: int, code: str, message: str, details=None) -> JSONResponse:
    rid = getattr(request.state, "request_id", "")
    return JSONResponse({"error": {"code": code, "message": message, "details": details, "request_id": rid}},
                        status_code=status, headers={"X-Request-Id": rid})


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    tracing.setup("omniqa-api", get_settings().otlp_endpoint)
    stop_metrics = metrics.serve()
    yield
    stop_metrics()
    tracing.shutdown()


def _route(request: Request) -> str:
    """The path template, for example /api/v1/projects/{project_id}. FastAPI leaves out an included router's prefix."""
    route = getattr(request.scope.get("route"), "path", None)
    if route is None:
        return "unmatched"
    prefix = next((p for p in ("/api/v1", "/internal/v1") if request.url.path.startswith(p + "/")), "")
    return route if route.startswith(prefix) else prefix + route


def _request_span(request: Request):
    """Workers continue the trace of their job. A trace id from the public side is ignored."""
    path = request.url.path
    if path in UNTRACED or path.endswith("/heartbeat"):
        return nullcontext()
    parent = tracing.from_headers(request.headers) if path.startswith("/internal/") else None
    return tracing.span(request.method, parent=parent, kind=SpanKind.SERVER, http_request_method=request.method,
                        omniqa_request_id=request.state.request_id)


def create_app() -> FastAPI:
    app = FastAPI(title="OmniQA API", version="1.0.0", docs_url="/api/docs", openapi_url="/api/openapi.json",
                  lifespan=_lifespan)

    @app.middleware("http")
    async def observe(request: Request, call_next):
        request.state.request_id = new_id("req")
        structlog.contextvars.bind_contextvars(request_id=request.state.request_id)
        started = time.perf_counter()
        with _request_span(request) as span:
            try:
                response = await call_next(request)
            except Exception:
                log.exception("unhandled_error", path=request.url.path)
                response = _error(request, 500, "internal", "Something went wrong on our side.")
            finally:
                structlog.contextvars.clear_contextvars()
            route = _route(request)
            if span:
                span.update_name(f"{request.method} {route}")
                tracing.annotate(span, http_route=route)
                tracing.finished(span, response.status_code)
        metrics.LATENCY.labels(request.method, route, response.status_code).observe(time.perf_counter() - started)
        response.headers["X-Request-Id"] = request.state.request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response

    @app.exception_handler(AppError)
    async def app_error(request: Request, e: AppError):
        return _error(request, e.status, e.code, e.message, e.details)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, e: RequestValidationError):
        # `input` is dropped: it may hold a password.
        details = [{"loc": list(x["loc"]), "message": x["msg"], "type": x["type"]} for x in e.errors()]
        return _error(request, 422, "invalid", "Some fields are not valid.", details)

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        with app_engine().connect() as c:
            c.execute(text("select 1"))
        return {"ok": True}

    for m in sorted(x.name for x in pkgutil.iter_modules(modules.__path__)):
        name = f"{modules.__name__}.{m}.router"
        if importlib.util.find_spec(name) is None:
            continue
        mod = importlib.import_module(name)
        if hasattr(mod, "router"):
            app.include_router(mod.router, prefix="/api/v1", tags=[m])
        if hasattr(mod, "internal_router"):
            app.include_router(mod.internal_router, prefix="/internal/v1", include_in_schema=False)
    return app
