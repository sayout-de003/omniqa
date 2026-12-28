"""Control worker: python -m omniqa.workflows.worker. It has database access and never touches customer code or pages."""

import asyncio
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import structlog
from omniqa_contracts import tracing
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
)
from temporalio.worker import Worker

from ..core import metrics
from ..core.config import get_settings
from ..modules.schedules.service import restore_missing
from . import activities
from .client import connect
from .qa_run import DailyMaintenanceWorkflow, MaintenanceWorkflow, QARunWorkflow, ScheduledRunWorkflow

log = structlog.get_logger()
WORKFLOWS = [QARunWorkflow, ScheduledRunWorkflow, MaintenanceWorkflow, DailyMaintenanceWorkflow]
SCHEDULE_CHECK_SECONDS = 300


async def ensure_maintenance(client: Client, task_queue: str) -> None:
    for id_, name, spec in (
        ("omniqa-maintenance", "MaintenanceWorkflow",
         ScheduleSpec(intervals=[ScheduleIntervalSpec(every=timedelta(minutes=1))])),
        ("omniqa-maintenance-daily", "DailyMaintenanceWorkflow", ScheduleSpec(cron_expressions=["10 3 * * *"])),
    ):
        try:
            await client.create_schedule(id_, Schedule(
                action=ScheduleActionStartWorkflow(name, id=id_, task_queue=task_queue), spec=spec,
                policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP)))
        except ScheduleAlreadyRunningError:
            pass


async def keep_schedules(client: Client, task_queue: str, stop: asyncio.Event) -> None:
    """At start and every few minutes: PostgreSQL has the schedules, Temporal only runs them. If Temporal was replaced or
    restored, everything periodic is back without anyone's help."""
    while not stop.is_set():
        try:
            await ensure_maintenance(client, task_queue)
            present = {s.id async for s in await client.list_schedules()}
            if restored := await asyncio.to_thread(restore_missing, present):
                log.warning("schedules_restored", count=restored)
        except Exception as e:  # noqa: BLE001 - Temporal or PostgreSQL is away; the next round tries again
            log.warning("schedule_check_failed", error=type(e).__name__)
        try:
            await asyncio.wait_for(stop.wait(), SCHEDULE_CHECK_SECONDS)
        except TimeoutError:
            pass


async def main() -> None:
    s = get_settings()
    tracing.setup("omniqa-control-worker", s.otlp_endpoint)
    client = await connect()
    stop_metrics = metrics.serve(queue=True)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    with ThreadPoolExecutor(16) as pool:
        async with Worker(client, task_queue=s.temporal_task_queue, workflows=WORKFLOWS, activities=activities.ALL,
                          activity_executor=pool, graceful_shutdown_timeout=timedelta(seconds=30)):
            log.info("control_worker_started", task_queue=s.temporal_task_queue)
            await keep_schedules(client, s.temporal_task_queue, stop)
    stop_metrics()
    tracing.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
