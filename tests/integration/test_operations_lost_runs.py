"""Temporal lost its data. PostgreSQL still knows the runs and the schedules."""

from datetime import timedelta

import pytest
from omniqa.core.tenancy import system_session
from omniqa.db import models as m
from omniqa.modules.schedules import service as schedules
from omniqa.modules.test_runs import service as runs
from sqlalchemy import update


@pytest.fixture
def run(make_org):
    org = make_org()

    def make(*, silent: timedelta, age: timedelta = timedelta(hours=1), status="running", started=True):
        with system_session() as db:
            r = m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, status=status,
                          created_at=m.now() - age, started_at=m.now() - age if started else None)
            db.add(r)
            db.flush()
            db.execute(update(m.TestRun).where(m.TestRun.id == r.id).values(updated_at=m.now() - silent))
            return r.id
    return make


def test_only_silent_runs_without_a_workflow_start_again(run, monkeypatch):
    lost, alive, recent = run(silent=timedelta(hours=1)), run(silent=timedelta(hours=1)), run(silent=timedelta(minutes=1))
    waiting, done = run(silent=timedelta(hours=1), started=False), run(silent=timedelta(hours=1), status="completed")
    old = run(silent=timedelta(hours=1), age=timedelta(days=5))
    started = []
    monkeypatch.setattr("omniqa.workflows.client.is_running", lambda id_: id_ not in (lost, old))
    monkeypatch.setattr(runs, "start_workflow", lambda r: started.append(r.id))
    assert runs.revive_lost_runs() == 2
    assert started == [lost]
    assert not {alive, recent, waiting, done} & set(started)
    with system_session() as db:
        row = db.get(m.TestRun, old)
        assert row.status == "failed" and "interrupted" in row.status_detail and row.finished_at


def test_schedules_that_temporal_forgot_are_created_again(make_org, monkeypatch):
    org = make_org()
    with system_session() as db:
        rows = [m.Schedule(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, name=n,
                           cron="0 3 * * *") for n in ("a", "b")]
        db.add_all(rows)
        db.flush()
        known, forgotten = rows
    created = []
    monkeypatch.setattr(schedules, "sync", lambda s: created.append(s.id))
    schedules.restore_missing({schedules._temporal_id(known)})
    assert forgotten.id in created and known.id not in created
