"""Worker runtime: lease a job, run its handler, report. One job at a time per process; scale with processes."""

import hashlib
import importlib
import json
import random
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from contextvars import copy_context
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import structlog
from omniqa_contracts import quality, tracing  # noqa: F401 - quality registers the input of LOGIC_STATEFUL
from omniqa_contracts.enums import EvidenceType, FailureClassification, Operation
from omniqa_contracts.protocol import (
    INPUT_MODELS,
    Account,
    EvidenceMeta,
    EvidenceReceipt,
    HeartbeatReply,
    JobEvent,
    JobResult,
    LeasedJob,
    LeaseRequest,
    LiveFrame,
    LiveReply,
)
from opentelemetry.context import get_current
from pydantic import BaseModel

from .config import VERSION, WorkerConfig
from .errors import DeadlineExceeded, InfrastructureError, JobCancelled, PolicyBlocked, WorkerError
from .live import Live
from .proxy import FilteringProxy
from .redact import Redactor

log = structlog.get_logger()


def _lazy(path: str) -> Callable[["JobContext"], dict]:
    module, name = path.split(":")

    def call(ctx: "JobContext") -> dict:
        return getattr(importlib.import_module(f"omniqa_worker.{module}"), name)(ctx)

    return call


# Imported on first use, so that an API-only worker needs no browser and a cloud worker no desktop drivers.
HANDLERS: dict[Operation, Callable[["JobContext"], dict]] = {
    Operation.BROWSER_DISCOVER: _lazy("browser.explore:discover"),
    Operation.BROWSER_EXECUTE_SCENARIO: _lazy("browser.runner:execute_scenario"),
    Operation.BROWSER_AUDIT: _lazy("browser.audit:audit"),
    Operation.API_EXECUTE_SCENARIO: _lazy("api_engine:execute_scenario"),
    Operation.CONNECTION_CHECK: _lazy("connection:check"),
    Operation.REPOSITORY_ANALYZE: _lazy("repo.handler:analyze"),
    Operation.REPAIR_VERIFY: _lazy("sandbox.handler:verify_repair"),
    Operation.DESKTOP_EXECUTE_SCENARIO: _lazy("desktop.handler:execute_scenario"),
    Operation.DESKTOP_DISCOVER: _lazy("desktop.explore:discover"),
    Operation.MOBILE_EXECUTE_SCENARIO: _lazy("mobile.handler:execute_scenario"),
    Operation.MOBILE_DISCOVER: _lazy("mobile.explore:discover"),
    Operation.DATABASE_CHECK: _lazy("database.handler:check"),
    Operation.PERFORMANCE_LOAD: _lazy("load.handler:run"),
    Operation.SECURITY_SCAN: _lazy("scan.handler:scan"),
    Operation.LOGIC_STATEFUL: _lazy("logic.handler:run"),
}


class LeaseLost(Exception):
    """Another worker may own the job now, so nothing more may be reported for it."""


class ControlPlane:
    """HTTP client of the internal API. Retries what is safe to repeat; every call here is idempotent."""

    def __init__(self, config: WorkerConfig, transport: httpx.BaseTransport | None = None):
        self.config = config
        self.http = httpx.Client(base_url=config.api_url.rstrip("/") + "/internal/v1", timeout=60, transport=transport,
                                 trust_env=transport is None, headers={"User-Agent": f"omniqa-worker/{VERSION}"})

    def _call(self, method: str, path: str, token: str, attempts: int = 6, missing: str | None = None,
              **kw) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}", **tracing.headers()}
        if "content" in kw:
            headers["Content-Type"] = "application/json"
        for attempt in range(attempts):
            self.config.alive()
            try:
                r = self.http.request(method, path, headers=headers, **kw)
                if missing and r.status_code == 404:
                    raise WorkerError(missing)
                if r.status_code in (401, 403, 404, 409, 410):
                    raise LeaseLost(f"{r.status_code} on {path}")
                if r.status_code < 500 and r.status_code != 429:
                    r.raise_for_status()
                    return r
                error: Exception = httpx.HTTPStatusError(str(r.status_code), request=r.request, response=r)
            except httpx.TransportError as e:
                error = e
            if attempt < attempts - 1:
                time.sleep(min(2**attempt, 20) * random.uniform(0.5, 1))
        raise InfrastructureError(f"Control plane call failed: {type(error).__name__}")

    def lease(self) -> LeasedJob | None:
        body = LeaseRequest(worker_name=self.config.name, worker_version=VERSION, operations=self.config.operations,
                            local_paths=[str(p) for p in self.config.local_paths])
        r = self.http.post("/jobs/lease", content=body.model_dump_json(),
                           headers={"Authorization": f"Bearer {self.config.token.get_secret_value()}",
                                    "Content-Type": "application/json"})
        if r.status_code == 204:
            return None
        r.raise_for_status()
        return LeasedJob.model_validate_json(r.content)

    def heartbeat(self, j: LeasedJob) -> HeartbeatReply:
        r = self._call("POST", f"/jobs/{j.job.job_id}/heartbeat", j.execution_token, attempts=1)
        return HeartbeatReply.model_validate_json(r.content)

    def events(self, j: LeasedJob, events: list[JobEvent]) -> None:
        self._call("POST", f"/jobs/{j.job.job_id}/events", j.execution_token, attempts=3,
                   json=[e.model_dump(mode="json") for e in events])

    def live(self, j: LeasedJob, frame: LiveFrame) -> LiveReply:
        r = self._call("POST", f"/jobs/{j.job.job_id}/live", j.execution_token, attempts=1, content=frame.model_dump_json())
        return LiveReply.model_validate_json(r.content)

    def upload(self, j: LeasedJob, meta: EvidenceMeta, data: bytes) -> EvidenceReceipt:
        r = self._call("POST", f"/jobs/{j.job.job_id}/evidence", j.execution_token,
                       data={"meta": meta.model_dump_json()}, files={"file": ("evidence", data, meta.mime_type)})
        receipt = EvidenceReceipt.model_validate_json(r.content)
        if receipt.sha256 != meta.sha256:
            raise InfrastructureError("Evidence was changed in transit")
        return receipt

    def download(self, j: LeasedJob, evidence_id: str) -> bytes:
        path = f"/jobs/{j.job.job_id}/evidence/{evidence_id}"
        return self._call("GET", path, j.execution_token, missing=f"Evidence {evidence_id} is not available").content

    def complete(self, j: LeasedJob, result: JobResult) -> None:
        self._call("POST", f"/jobs/{j.job.job_id}/complete", j.execution_token, attempts=8,
                   content=result.model_dump_json())


class JobContext:
    """What a handler may use. It has no access to tokens or to the control-plane client's credentials."""

    def __init__(self, leased: LeasedJob, api: ControlPlane, config: WorkerConfig, workdir: Path, proxy: FilteringProxy):
        self._leased, self._api = leased, api
        self.config = config
        self.job = leased.job
        self.input: Any = INPUT_MODELS[leased.job.operation].model_validate(leased.job.input)
        self.accounts: list[Account] = leased.accounts
        self.secrets: dict[str, str] = leased.secrets
        self.policy = leased.job.policy
        self.workdir = workdir
        self.proxy = proxy
        self.proxy_url = proxy.url
        self.usage: dict[str, float] = {}
        self.evidence_ids: list[str] = []
        self.redactor = Redactor([a.password for a in leased.accounts], [a.username for a in leased.accounts])
        for value in leased.secrets.values():
            self.redactor.add_secret(value)
        source = getattr(self.input, "source", None)
        if source is not None and source.token:
            self.redactor.add_secret(source.token)
        self._cancel = threading.Event()
        self._pause = threading.Event()
        self._reason = "The run was cancelled"
        self.lease_lost = False
        self.shutting_down = False
        self._deadline = time.monotonic() + self.policy.budget.timeout_seconds
        self.live = Live(lambda frame: api.live(leased, frame))
        self._events: list[JobEvent] = []
        self._events_lock = threading.Lock()

    # ---- control
    def account(self, role: str | None) -> Account | None:
        return next((a for a in self.accounts if a.role == role), None) if role else None

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def remaining_seconds(self) -> float:
        return self._deadline - time.monotonic()

    def check_cancelled(self) -> None:
        """Call between units of work. Blocks while the run is paused or a person has taken over; that time does not use
        the budget."""
        self.live.refresh()
        paused_at = time.monotonic() if self._waits() else None
        while self._waits() and not self._cancel.is_set():
            if not self.live.act():
                time.sleep(0.25)
        if paused_at is not None:
            self._deadline += time.monotonic() - paused_at
        if self._cancel.is_set():
            raise JobCancelled(self._reason)
        if self.remaining_seconds() <= 0:
            raise DeadlineExceeded(f"The job reached its limit of {self.policy.budget.timeout_seconds} seconds")

    def _waits(self) -> bool:
        return self._pause.is_set() or self.live.held

    def cancel(self, reason: str) -> None:
        self._reason = reason
        self._cancel.set()

    def allow_local_path(self, path: str) -> Path:
        """The real path, if the person running this agent shared it. Symbolic links cannot lead outside."""
        real = Path(path).expanduser().resolve()
        if not any(real.is_relative_to(Path(root).expanduser().resolve()) for root in self.config.local_paths):
            raise PolicyBlocked("This agent was not started with access to that folder")
        return real

    # ---- reporting
    def event(self, type: str, message: str, **data: Any) -> None:
        e = JobEvent(type=type, message=self.redactor.text(message)[:2000], data=self.redactor.value(data),
                     at=datetime.now(UTC))
        with self._events_lock:
            self._events.append(e)
            del self._events[:-2000]  # an unreachable control plane must not exhaust memory

    def flush_events(self) -> None:
        with self._events_lock:
            batch, self._events = self._events, []
        for i in range(0, len(batch), 100):
            try:
                self._api.events(self._leased, batch[i : i + 100])
            except (InfrastructureError, httpx.HTTPError) as e:
                log.warning("events_dropped", count=len(batch) - i, error=type(e).__name__)
                return

    def upload(self, type: EvidenceType, data: bytes | str, mime_type: str, label: str = "",
               scenario_execution_id: str | None = None, extra: dict[str, Any] | None = None) -> str:
        """Text is redacted here. Binary data must be free of secrets already."""
        if isinstance(data, str):
            data = self.redactor.text(data).encode()
        meta = EvidenceMeta(type=type, mime_type=mime_type, sha256=hashlib.sha256(data).hexdigest(),
                            label=self.redactor.text(label)[:300], scenario_execution_id=scenario_execution_id,
                            data=self.redactor.value(extra or {}))
        evidence_id = self._api.upload(self._leased, meta, data).evidence_id
        self.evidence_ids.append(evidence_id)
        self.meter("evidence_bytes", len(data))
        return evidence_id

    def upload_json(self, type: EvidenceType, value: Any, label: str = "", **kw) -> str:
        """Redacts inside the structure, so that the result is always valid JSON."""
        plain = value.model_dump(mode="json") if isinstance(value, BaseModel) else value
        data = json.dumps(self.redactor.value(plain), default=str).encode()
        return self.upload(type, data, "application/json", label, **kw)

    def download(self, evidence_id: str) -> bytes:
        return self._api.download(self._leased, evidence_id)

    def meter(self, name: str, quantity: float) -> None:
        self.usage[name] = self.usage.get(name, 0) + quantity


class Worker:
    def __init__(self, config: WorkerConfig, transport: httpx.BaseTransport | None = None):
        self.config = config
        self.api = ControlPlane(config, transport)
        self._stop = threading.Event()
        self._current: JobContext | None = None

    def stop(self) -> None:
        """Safe in a signal handler: no new jobs, the current one gets the grace period."""
        # In a thread: the signal may have interrupted wait(), which then still holds the event's lock.
        threading.Thread(target=self._stop.set, daemon=True).start()
        timer = threading.Timer(self.config.shutdown_grace_seconds, self.abort)
        timer.daemon = True
        timer.start()

    def abort(self) -> None:
        """Cancels the current job. The control plane may give it to another worker."""
        if ctx := self._current:
            ctx.shutting_down = True
            ctx.cancel("The worker is shutting down")

    def run_forever(self) -> None:
        log.info("worker_started", name=self.config.name, operations=[str(o) for o in self.config.operations])
        delay = self.config.poll_seconds
        while not self._stop.is_set():
            self.config.alive()
            try:
                busy = self.run_once()
                delay = self.config.poll_seconds
            except httpx.HTTPStatusError as e:
                if e.response.status_code in (401, 403):
                    raise SystemExit("The control plane rejected this worker's token.") from None
                busy, delay = False, min(delay * 2, 60)
                log.warning("lease_failed", status=e.response.status_code)
            except httpx.TransportError as e:
                busy, delay = False, min(delay * 2, 60)
                log.warning("lease_failed", error=type(e).__name__)
            if not busy:
                self._stop.wait(delay * random.uniform(0.8, 1.2))
        log.info("worker_stopped")

    def run_once(self) -> bool:
        leased = self.api.lease()
        if leased is None:
            return False
        self._execute(leased)
        return True

    def _execute(self, leased: LeasedJob) -> None:
        job = leased.job
        started = datetime.now(UTC)
        bound = structlog.contextvars.bound_contextvars(job_id=job.job_id, trace_id=job.trace_id)
        workdir = Path(tempfile.mkdtemp(prefix="omniqa-job-"))
        done = threading.Event()
        ctx: JobContext | None = None
        try:
            with bound, tracing.span("job.run", trace_id=job.trace_id, omniqa_job_id=job.job_id, omniqa_run_id=job.run_id,
                                     omniqa_operation=str(job.operation), omniqa_attempt=job.attempt,
                                     omniqa_worker_version=VERSION) as span, \
                    FilteringProxy(job.policy.network) as proxy:
                proxy.trace_parent = get_current()
                result = JobResult(lease_id=leased.lease_id, ok=False, started_at=started, finished_at=started)
                keeper = None
                try:
                    ctx = self._current = JobContext(leased, self.api, self.config, workdir, proxy)
                    keeper = threading.Thread(target=copy_context().run, args=(self._keep_alive, leased, ctx, done),
                                              daemon=True)
                    keeper.start()
                    threading.Thread(target=copy_context().run, args=(ctx.live.run, done), daemon=True).start()
                    log.info("job_started", operation=str(job.operation), attempt=job.attempt)
                    result.output = HANDLERS[job.operation](ctx)
                    result.ok = True
                except WorkerError as e:
                    result.failure_classification = e.classification
                    result.error, result.retryable = str(e), e.retryable
                    if ctx and ctx.shutting_down:
                        result.failure_classification = FailureClassification.INFRASTRUCTURE_FAILURE
                        result.retryable = True
                except LeaseLost:
                    ctx.lease_lost = True
                except Exception as e:  # noqa: BLE001 - a handler fault must become a reported result
                    # Without a context there is no redactor, and a validation error quotes the job input.
                    log.error("handler_failed", error=type(e).__name__,
                              detail=ctx.redactor.text(str(e))[:500] if ctx else "")
                    result.failure_classification = FailureClassification.INFRASTRUCTURE_FAILURE
                    result.error, result.retryable = f"{type(e).__name__}: {e}", True
                finally:
                    done.set()
                    if keeper:
                        keeper.join(15)
                if ctx is None:
                    result.error = "The job input is not valid for this worker version"
                    result.retryable = False
                elif not ctx.lease_lost:
                    ctx.flush_events()
                    result.error = ctx.redactor.text(result.error)[:2000] if result.error else None
                    result.output = ctx.redactor.value(result.output)
                    result.usage, result.evidence_ids = ctx.usage, ctx.evidence_ids
                tracing.annotate(span, omniqa_outcome="lease_lost" if ctx is not None and ctx.lease_lost else
                                 "ok" if result.ok else str(result.failure_classification or "invalid"))
                if ctx is not None and ctx.lease_lost:
                    log.warning("lease_lost")
                    return
                result.finished_at = datetime.now(UTC)
                self.api.complete(leased, result)
                log.info("job_finished", ok=result.ok, classification=result.failure_classification)
        except LeaseLost:
            log.warning("lease_lost")
        except InfrastructureError as e:  # the lease expires and the control plane retries the job
            log.error("result_not_delivered", error=str(e))
        finally:
            self._current = None
            shutil.rmtree(workdir, ignore_errors=True)

    def _keep_alive(self, leased: LeasedJob, ctx: JobContext, done: threading.Event) -> None:
        expires = leased.lease_expires_at
        next_beat = 0.0
        while not done.wait(1):
            self.config.alive()
            if time.monotonic() >= next_beat:
                next_beat = time.monotonic() + leased.heartbeat_seconds
                try:
                    reply = self.api.heartbeat(leased)
                    expires = reply.lease_expires_at
                    if reply.cancel:
                        ctx.cancel("The run was cancelled")
                    ctx._pause.set() if reply.pause else ctx._pause.clear()
                    ctx.live.watch(reply.watch)
                except LeaseLost:
                    ctx.lease_lost = True
                    ctx.cancel("The lease was lost")
                    return
                except (InfrastructureError, httpx.HTTPError):
                    if datetime.now(UTC) >= expires:
                        ctx.lease_lost = True
                        ctx.cancel("The control plane is unreachable")
                        return
            try:
                ctx.flush_events()
            except LeaseLost:
                ctx.lease_lost = True
                ctx.cancel("The lease was lost")
                return
