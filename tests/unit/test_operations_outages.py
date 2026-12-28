"""What a request costs while Redis or Temporal is down."""

import threading
import time

import pytest
import redis
from omniqa.core import events
from omniqa.workflows import client
from temporalio.service import RPCError, RPCStatusCode


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(events, "_quiet_until", 0.0)
    monkeypatch.setattr(client, "_quiet_until", 0.0)


def test_redis_down_costs_one_attempt(monkeypatch):
    calls = []

    class Down:
        def publish(self, *a):
            calls.append(a)
            raise redis.ConnectionError("down")

    monkeypatch.setattr(events, "redis_client", lambda: Down())
    for _ in range(50):
        events.publish("run", "id", {"a": 1})
    assert len(calls) == 1
    monkeypatch.setattr(events, "_quiet_until", time.monotonic() - 1)
    events.publish("run", "id", {"a": 1})
    assert len(calls) == 2


@pytest.mark.parametrize(("error", "attempts"), [
    (RuntimeError("cannot connect"), 1), (TimeoutError(), 1),
    (RPCError("gone", RPCStatusCode.UNAVAILABLE, b""), 1),
    (RPCError("no such workflow", RPCStatusCode.NOT_FOUND, b""), 3),  # Temporal answered, so it is not down
])
def test_temporal_down_costs_one_attempt(monkeypatch, error, attempts):
    calls = []

    def call(_fn, **_kw):
        calls.append(1)
        raise error

    monkeypatch.setattr(client, "call", call)
    assert [client.signal_run("run_1", "job_finished", "j") for _ in range(3)] == [False] * 3
    assert len(calls) == attempts


def test_a_worker_stops_even_if_the_signal_arrives_while_it_waits():
    from omniqa_worker.config import WorkerConfig
    from omniqa_worker.runtime import Worker

    worker = Worker(WorkerConfig(token="t", shutdown_grace_seconds=0.1))
    stopped = threading.Event()
    # The state in which a signal can interrupt Event.wait(): its lock is held by the very thread that runs the handler.
    with worker._stop._cond:
        worker.stop()
        stopped.set()
    assert stopped.is_set() and worker._stop.wait(2)
