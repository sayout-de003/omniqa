"""Temporal access for synchronous code. One client on one background event loop per process."""

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from temporalio.client import Client
from temporalio.exceptions import WorkflowAlreadyStartedError

from ..core.config import get_settings
from ..core.errors import Unavailable

log = structlog.get_logger()
_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_client: Client | None = None


def _background_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="temporal-client").start()
        return _loop


async def _get_client() -> Client:
    global _client
    if _client is None:
        s = get_settings()
        _client = await Client.connect(s.temporal_address, namespace=s.temporal_namespace)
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


def signal_run(run_id: str, signal: str, *args: Any) -> bool:
    """Best effort: the workflow also polls the database, so a lost signal only delays it."""

    async def go(c: Client):
        await c.get_workflow_handle(workflow_id(run_id)).signal(signal, args=list(args))

    try:
        call(go)
        return True
    except Exception as e:
        log.warning("workflow_signal_failed", run_id=run_id, signal=signal, error=str(e))
        return False
