"""Control worker: python -m omniqa.workflows.worker. It has database access and never touches customer code or pages."""

import asyncio
import signal
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import structlog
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

from ..core.config import get_settings
from . import activities
from .qa_run import DailyMaintenanceWorkflow, MaintenanceWorkflow, QARunWorkflow, ScheduledRunWorkflow

log = structlog.get_logger()
WORKFLOWS = [QARunWorkflow, ScheduledRunWorkflow, MaintenanceWorkflow, DailyMaintenanceWorkflow]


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


async def main() -> None:
    s = get_settings()
    client = await Client.connect(s.temporal_address, namespace=s.temporal_namespace)
    await ensure_maintenance(client, s.temporal_task_queue)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    with ThreadPoolExecutor(16) as pool:
        async with Worker(client, task_queue=s.temporal_task_queue, workflows=WORKFLOWS, activities=activities.ALL,
                          activity_executor=pool, graceful_shutdown_timeout=timedelta(seconds=30)):
            log.info("control_worker_started", task_queue=s.temporal_task_queue)
            await stop.wait()


if __name__ == "__main__":
    asyncio.run(main())
