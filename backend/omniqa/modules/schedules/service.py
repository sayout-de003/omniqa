"""Schedules. The row is what the customer sees; a Temporal schedule with the same id fires it."""

import re

from sqlalchemy import select
from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleState,
)
from temporalio.service import RPCError, RPCStatusCode

from ...core.config import get_settings
from ...core.errors import Invalid, Unavailable
from ...core.tenancy import system_session
from ...db import models as m
from ...workflows.client import call

_FIELD = r"(\*|[0-9A-Za-z]+(-[0-9A-Za-z]+)?)(/[0-9]+)?(,(\*|[0-9A-Za-z]+(-[0-9A-Za-z]+)?)(/[0-9]+)?)*"
_CRON = re.compile(rf"^{_FIELD}( {_FIELD}){{4}}$")


def _minutes(field: str) -> set[int]:
    """The minutes a cron minute field matches."""
    out: set[int] = set()
    try:
        for part in field.split(","):
            span, _, step = part.partition("/")
            first, _, last = span.partition("-")
            low = 0 if first == "*" else int(first)
            high = 59 if first == "*" or (step and not last) else int(last or first)
            out.update(range(low, high + 1, int(step or 1)))
    except ValueError:
        raise Invalid("The minute field of this cron expression is not valid.") from None
    if not out or max(out) > 59:
        raise Invalid("The minute field of this cron expression is not valid.")
    return out


def check_cron(cron: str) -> str:
    cron = " ".join(cron.split())
    if not _CRON.match(cron):
        raise Invalid("Enter a cron expression with five fields, for example 0 2 * * 1-5 (UTC).")
    if len(_minutes(cron.split()[0])) > 4:
        raise Invalid("A schedule can run at most four times an hour.")
    return cron


def _temporal_id(s: m.Schedule) -> str:
    return f"schedule:{s.id}"


def sync(s: m.Schedule) -> None:
    """Create or replace the Temporal schedule. Raises, so that the caller's transaction rolls back with it."""

    async def go(c: Client):
        handle = c.get_schedule_handle(_temporal_id(s))
        try:
            await handle.delete()
        except RPCError as e:
            if e.status != RPCStatusCode.NOT_FOUND:
                raise
        await c.create_schedule(_temporal_id(s), Schedule(
            action=ScheduleActionStartWorkflow("ScheduledRunWorkflow", args=[s.organization_id, s.id],
                                               id=f"scheduled:{s.id}", task_queue=get_settings().temporal_task_queue),
            spec=ScheduleSpec(cron_expressions=[s.cron], time_zone_name="UTC"),
            policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP), state=ScheduleState(paused=not s.enabled)))

    try:
        call(go)
    except RPCError as e:
        if e.status == RPCStatusCode.INVALID_ARGUMENT:
            raise Invalid("This cron expression is not valid.") from e
        raise Unavailable("The schedule could not be saved. Try again.") from e


def remove(s: m.Schedule) -> None:
    async def go(c: Client):
        try:
            await c.get_schedule_handle(_temporal_id(s)).delete()
        except RPCError as e:
            if e.status != RPCStatusCode.NOT_FOUND:
                raise

    try:
        call(go)
    except RPCError as e:
        raise Unavailable("The schedule could not be removed. Try again.") from e


def restore_missing(present: set[str]) -> int:
    """Recreate what Temporal no longer has, for example after it was replaced. `present` holds its schedule ids."""
    with system_session() as db:
        missing = [s for s in db.scalars(select(m.Schedule)) if _temporal_id(s) not in present]
    for s in missing:
        sync(s)
    return len(missing)
