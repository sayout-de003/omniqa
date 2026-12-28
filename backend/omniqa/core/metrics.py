"""Prometheus metrics. Served on their own address (OMNIQA_METRICS_BIND), never on the public API port.

Labels are fixed vocabularies: no organisation, run or user appears in a metric."""

from collections.abc import Callable, Iterator

import structlog
from prometheus_client import REGISTRY, Counter, Histogram, start_http_server
from prometheus_client.core import GaugeMetricFamily
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from .config import get_settings
from .tenancy import system_session

log = structlog.get_logger()

# 0.3 s and 5 s are the targets of PRD section 15, so the share that meets them can be read off exactly.
LATENCY = Histogram("omniqa_http_seconds", "Time to answer an API request", ["method", "route", "status"],
                    buckets=(.01, .025, .05, .1, .2, .3, .5, 1, 2.5, 5, 10, 30))
DISPATCH = Histogram("omniqa_job_dispatch_seconds", "Time from a job being ready to a worker leasing it",
                     ["operation", "pool"], buckets=(.25, .5, 1, 1.5, 2, 2.5, 3, 4, 5, 10, 30, 60, 300, 1800))
LEASE_EXPIRED = Counter("omniqa_job_lease_expired_total", "Leases lost because a worker went silent", ["operation"])
JOBS = Counter("omniqa_jobs_finished_total", "Jobs that ended, by result. `dead` has used up its attempts",
               ["operation", "status"])
RUNS = Counter("omniqa_runs_finished_total", "Test runs that ended, by result", ["kind", "status"])


def after_commit(db: Session, count: Callable[[], None]) -> None:
    """Counts what was really stored, and not a transaction that was rolled back."""
    pending: list[Callable[[], None]] = db.info.setdefault("metrics", [])
    pending.append(count)
    if db.info.get("metrics_hook"):
        return
    db.info["metrics_hook"] = True

    @event.listens_for(db, "after_commit")
    def _count(_db):
        while pending:
            pending.pop()()

    @event.listens_for(db, "after_rollback")
    def _forget(_db):
        pending.clear()


_QUEUE = text("""
    select j.operation, case when j.agent_id is null then 'cloud' else 'agent' end as pool, count(*) as waiting,
           extract(epoch from now() - min(j.available_at)) as oldest
    from test_jobs j left join test_runs r on r.id = j.run_id
    where j.status = 'queued' and j.available_at <= now() and not coalesce(r.pause_requested, false)
    group by 1, 2""")
_LEASED = text("select operation, count(*) from test_jobs where status = 'leased' group by 1")


class QueueCollector:
    """Reads the queue when Prometheus asks. Register it in one kind of process only."""

    def describe(self) -> Iterator[GaugeMetricFamily]:
        return iter(())  # no database access at registration

    def collect(self) -> Iterator[GaugeMetricFamily]:
        waiting = GaugeMetricFamily("omniqa_jobs_waiting", "Jobs ready to be leased", labels=["operation", "pool"])
        age = GaugeMetricFamily("omniqa_job_queue_age_seconds", "Age of the oldest job that is ready to be leased",
                                labels=["operation", "pool"])
        leased = GaugeMetricFamily("omniqa_jobs_leased", "Jobs that a worker holds", labels=["operation"])
        try:
            with system_session() as db:
                for operation, pool, n, oldest in db.execute(_QUEUE):
                    waiting.add_metric([operation, pool], n)
                    age.add_metric([operation, pool], max(0.0, float(oldest)))
                for operation, n in db.execute(_LEASED):
                    leased.add_metric([operation], n)
        except Exception as e:  # noqa: BLE001 - the other metrics must stay readable while the database is down
            log.warning("queue_metrics_failed", error=type(e).__name__)
            return
        yield from (waiting, age, leased)


def serve(*, queue: bool = False) -> Callable[[], None]:
    """Start the metrics endpoint if one is configured. Returns the function that stops it."""
    bind = get_settings().metrics_bind
    if not bind:
        return lambda: None
    host, _, port = bind.rpartition(":")
    collector = QueueCollector() if queue else None
    if collector:
        REGISTRY.register(collector)
    server, thread = start_http_server(int(port), host.strip("[]") or "0.0.0.0")  # noqa: S104 - the operator chose it

    def stop() -> None:
        server.shutdown()
        server.server_close()
        thread.join(5)
        if collector:
            REGISTRY.unregister(collector)

    return stop
