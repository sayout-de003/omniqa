"""Database checks on real SQLite files. PostgreSQL is covered in tests/integration/test_checks_postgres.py."""

import json
import sqlite3
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import DatabaseCheckInput
from omniqa_worker.database import engines, handler
from omniqa_worker.database.checks import Checker, safe_values
from omniqa_worker.database.schema import Schema, Table, declared_nullable
from omniqa_worker.errors import EnvironmentFailure, JobCancelled, PolicyBlocked
from omniqa_worker.redact import Redactor

SQL = """
create table customers (id integer primary key, email text, name text);
create table orders (id integer primary key, customer_id integer references customers(id), total int not null);
create table invoices (id integer primary key, order_id integer, note text);
create table comments (id integer primary key, target_id integer, target_type text);
insert into customers values (1, 'ana@example.com', 'Ana'), (2, 'ana@example.com', 'Bo'), (3, null, 'Cy');
insert into orders values (10, 1, 5), (11, 77, 5), (12, null, 5);
insert into invoices values (20, 10, 'x'), (21, 99, 'y');
insert into comments values (1, 5, 'order');
"""
MODELS = [
    {"name": "Customer", "table": "customers", "path": "app/models.py", "line": 3, "fields": [
        {"name": "id", "type": "Mapped[int]", "primary_key": True}, {"name": "email", "type": "Mapped[str]", "unique": True},
        {"name": "phone", "type": "Mapped[str]"}]},
    {"name": "Refund", "table": "refunds", "path": "app/models.py", "line": 9, "fields": [{"name": "id", "type": "int"}]},
    {"name": "Old", "table": "ancient", "path": "db/migrations/1.sql", "fields": [{"name": "id"}]},
]


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "shop.db"
    c = sqlite3.connect(p)
    c.executescript(SQL)
    c.commit()
    c.close()
    return p


def context(path, *, private=True, check=lambda: None, url=None, **task):
    uploads = []

    def allow(p):
        if str(p) != str(path):
            raise PolicyBlocked("This agent was not started with access to that folder")
        return path

    ctx = SimpleNamespace(
        input=DatabaseCheckInput(engine="sqlite", **task), secrets={"database_url": url or f"sqlite:///{path}"},
        policy=SimpleNamespace(network=SimpleNamespace(allow_private=private)), redactor=Redactor(), check_cancelled=check,
        event=lambda *a, **k: None, allow_local_path=allow, uploads=uploads,
        upload_json=lambda kind, value, label: uploads.append(json.dumps(value, default=str)) or "ev1")
    return ctx


def kinds(out):
    return {(o["kind"], o["data"]["table"]) for o in out["observations"]}


def test_finds_orphans_duplicates_nulls_and_drift_without_leaking_values(path):
    ctx = context(path, expected_models=MODELS)
    out = handler.check(ctx)
    assert kinds(out) == {
        ("orphaned_rows", "orders"), ("possible_orphaned_rows", "invoices"), ("duplicate_rows", "customers"),
        ("unexpected_nulls", "customers"), ("schema_drift", "customers"), ("schema_drift", "refunds")}
    by_kind = {o["kind"]: o for o in out["observations"]}
    assert "Values of id: 11." in by_kind["orphaned_rows"]["detail"]
    assert "Values of id: 1, 2." in by_kind["duplicate_rows"]["detail"]
    assert by_kind["orphaned_rows"]["evidence_level"] == "deterministic"
    assert by_kind["possible_orphaned_rows"]["evidence_level"] == "runtime"
    assert "phone" in next(o for o in out["observations"] if o["key"] == "db:schema_drift:customers")["detail"]
    everything = json.dumps(out) + "".join(ctx.uploads)
    assert "ana@example.com" not in everything and "Bo" not in everything and out["problems"] == {}


def test_a_column_that_never_matches_is_not_reported(path):
    c = sqlite3.connect(path)
    c.execute("delete from invoices where order_id = 10")
    c.commit()
    out = handler.check(context(path))
    assert ("possible_orphaned_rows", "invoices") not in kinds(out)
    assert any("something else" in n for n in out["metrics"]["database"]["notes"])


def test_the_connection_itself_refuses_writes(path):
    db = engines.Sqlite(path, lambda: None)
    for sql in ("delete from orders", "create table x (a)", "update orders set total = 0"):
        with pytest.raises(engines.QueryFailed):
            db.rows(sql)
    db.close()
    assert sqlite3.connect(path).execute("select count(*) from orders").fetchone() == (3,)


def test_rows_that_break_a_not_null_rule_are_found(tmp_path):
    p = tmp_path / "x.db"
    c = sqlite3.connect(p)
    c.execute("create table t (id integer primary key, n int check (n > 0))")
    c.execute("insert into t values (1, null)")
    c.commit()
    c.execute("pragma writable_schema = on")
    c.execute("update sqlite_master set sql = replace(sql, 'n int', 'n int not null')")
    c.commit()
    c.close()
    out = handler.check(context(p))
    assert ("constraint_violated", "t") in kinds(out)
    assert any("CHECK rules" in n for n in out["metrics"]["database"]["notes"])


def test_row_limit_is_disclosed_and_slow_queries_stop(path, monkeypatch):
    out = handler.check(context(path, row_limit=1))
    assert any("at most 1 rows" in n for n in out["metrics"]["database"]["notes"])
    monkeypatch.setattr(engines, "STATEMENT_SECONDS", 0.05)
    db = engines.Sqlite(path, lambda: None)
    with pytest.raises(engines.QueryFailed, match="too long"):
        db.rows("with recursive c(n) as (select 1 union all select n + 1 from c) select count(*) from c")


def test_cancellation_interrupts_a_running_query(path):
    first = {"n": 0}

    def check():
        first["n"] += 1
        if first["n"] > 3:
            raise JobCancelled("The run was cancelled")

    db = engines.Sqlite(path, check)
    with pytest.raises(JobCancelled):
        db.rows("with recursive c(n) as (select 1 union all select n + 1 from c) select count(*) from c")


def test_missing_tables_make_the_check_incomplete(path):
    out = handler.check(context(path, tables=["orders", "nope"]))
    assert "nope" in out["problems"]["database"] and out["metrics"]["database"]["tables"] == 1


@pytest.mark.parametrize(("url", "private", "error"), [
    ("postgresql://u:p@10.0.0.5/shop", False, PolicyBlocked), ("postgresql://u:p@169.254.169.254/x", True, PolicyBlocked),
    ("postgresql://u:p@127.0.0.1/shop", False, PolicyBlocked), ("mysql://u:p@h.test/a?init_command=drop", True, PolicyBlocked),
    ("postgresql://u:p@8.8.8.8/a?sslmode=disable", False, PolicyBlocked), ("postgresql://u:p@a,b/x", True, PolicyBlocked),
    ("sqlite:////etc/passwd", True, PolicyBlocked), ("oracle://u:p@h/x", True, PolicyBlocked)])
def test_addresses_files_and_options_that_are_not_allowed(path, url, private, error):
    with pytest.raises(error) as e:
        engines.connect(context(path, private=private, url=url))
    assert "u:p" not in str(e.value)


def test_sqlite_is_never_read_in_the_cloud(path):
    with pytest.raises(PolicyBlocked):
        engines.connect(context(path, private=False))
    path.write_text("this is not a database, but it is long enough to look at")
    with pytest.raises(EnvironmentFailure):
        engines.connect(context(path))


def test_only_numbers_and_uuids_are_shown():
    uid = "6f1c1f9e-2f0e-4a51-9d55-0d2b8d0c7a11"
    assert safe_values([1, "ana@example.com", uid, None, True, b"x"]) == ["1", uid]
    t = Table("t", "t")
    assert Checker(None, Schema({"t": t}), only=[], row_limit=1, expected=[]).tables == [t]


@pytest.mark.parametrize(("field", "expected"), [
    ({"type": "Mapped[str]"}, False), ({"type": "Mapped[str | None]"}, True), ({"type": "CharField"}, False),
    ({"type": "CharField", "null": True}, True), ({"type": "String"}, None), ({"type": "int", "primary_key": True}, False),
    ({"type": "Optional[int]"}, True), ({"type": "text", "nullable": True}, True)])
def test_what_the_source_says_about_nulls(field, expected):
    assert declared_nullable(field) is expected
