"""Temporal access for synchronous code. One client on one background event loop per process."""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from omniqa_contracts import tracing
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError, RPCStatusCode

from ..core.config import get_settings
from ..core.errors import Unavailable

log = structlog.get_logger()
_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_client: Client | None = None
SIGNAL_PAUSE = 15  # seconds without signals after one failed
_quiet_until = 0.0


def _background_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="temporal-client").start()
        return _loop


async def connect() -> Client:
    """With tracing on, the caller's span is passed to workflows and activities, also by a worker of this client."""
    s = get_settings()
    interceptors = []
    if tracing.enabled():
        from temporalio.contrib.opentelemetry import TracingInterceptor

        interceptors.append(TracingInterceptor(tracing.tracer()))
    return await Client.connect(s.temporal_address, namespace=s.temporal_namespace, interceptors=interceptors)


async def _get_client() -> Client:
    global _client
    if _client is None:
        _client = await connect()
    return _client


def call(fn: Callable[[Client], Awaitable[Any]], timeout: float = 5) -> Any:
    async def run():
        return await fn(await _get_client())

    future = asyncio.run_coroutine_threadsafe(run(), _background_loop())
    try:
        return future.result(timeout)
    except TimeoutError:
        future.cancel()
        raise Unavailable("The workflow service did not answer in time.") from None
    except RuntimeError as e:  # raised by Client.connect when the server cannot be reached
        raise Unavailable("The workflow service is not reachable.") from e


def workflow_id(run_id: str) -> str:
    return f"run:{run_id}"


def start_run(org_id: str, run_id: str) -> None:
    async def go(c: Client):
        try:
            await c.start_workflow("QARunWorkflow", args=[org_id, run_id], id=workflow_id(run_id),
                                   task_queue=get_settings().temporal_task_queue)
        except WorkflowAlreadyStartedError:
            pass

    call(go)


def is_running(run_id: str) -> bool:
    async def go(c: Client) -> bool:
        try:
            description = await c.get_workflow_handle(workflow_id(run_id)).describe()
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                return False
            raise
        return description.status == WorkflowExecutionStatus.RUNNING

    return call(go)


def signal_run(run_id: str, signal: str, *args: Any) -> bool:
    """Best effort: the workflow also polls the database, so a lost signal only delays it. After a failure signals
    pause for a moment: while Temporal is down, workers must not wait for a timeout with every result they report."""
    global _quiet_until
    if time.monotonic() < _quiet_until:
        return False

    async def go(c: Client):
        await c.get_workflow_handle(workflow_id(run_id)).signal(signal, args=list(args))

    try:
        call(go, timeout=3)
        return True
    except RPCError as e:
        if e.status != RPCStatusCode.NOT_FOUND:  # not found: this run has no workflow, but Temporal is there
            _quiet_until = time.monotonic() + SIGNAL_PAUSE
        log.warning("workflow_signal_failed", run_id=run_id, signal=signal, error=str(e))
        return False
    except Exception as e:
        _quiet_until = time.monotonic() + SIGNAL_PAUSE
        log.warning("workflow_signal_failed", run_id=run_id, signal=signal, error=str(e))
        return False
