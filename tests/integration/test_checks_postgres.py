"""The database check against the real PostgreSQL service."""

import json
import os
from types import SimpleNamespace
from urllib.parse import urlsplit

import psycopg
import pytest
from omniqa_contracts.protocol import DatabaseCheckInput
from omniqa_worker.database import engines, handler
from omniqa_worker.redact import Redactor

ADMIN = os.environ.get("OMNIQA_TEST_ADMIN_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")
SQL = """
create table customers (id serial primary key, email text);
create table orders (id serial primary key, customer_id int, total int);
create table invoices (id serial primary key, order_id int);
insert into customers (email) values ('ana@example.com'), ('ana@example.com'), (null);
insert into orders (customer_id, total) values (1, 5), (77, -1), (null, 3);
insert into invoices (order_id) values (1), (99);
alter table orders add constraint orders_customer foreign key (customer_id) references customers (id) not valid;
alter table orders add constraint orders_total check (total > 0) not valid;
create unique index customers_lower on customers (id, email);
"""
MODELS = [{"name": "Customer", "table": "customers", "path": "models.py", "line": 1, "fields": [
    {"name": "id", "type": "int", "primary_key": True}, {"name": "email", "type": "Mapped[str]", "unique": True}]}]


@pytest.fixture
def url():
    name = f"omniqa_check_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
    target = urlsplit(ADMIN)._replace(path=f"/{name}").geturl()
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'drop database if exists "{name}" with (force)')
        c.execute(f'create database "{name}"')
    with psycopg.connect(target, autocommit=True) as c:
        c.execute(SQL)
        with pytest.raises(psycopg.errors.UniqueViolation):  # leaves an invalid index behind
            c.execute("create unique index concurrently customers_email on customers (email)")
    yield target
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute(f'drop database if exists "{name}" with (force)')


def context(url, uploads=None):
    return SimpleNamespace(
        input=DatabaseCheckInput(engine="postgresql", expected_models=MODELS), secrets={"database_url": url},
        policy=SimpleNamespace(network=SimpleNamespace(allow_private=True)), redactor=Redactor(), check_cancelled=lambda: None,
        event=lambda *a, **k: None, upload_json=lambda kind, value, label: (uploads if uploads is not None else []).append(
            json.dumps(value, default=str)) or "ev1")


def test_finds_real_problems_without_leaking_values(url):
    uploads = []
    out = handler.check(context(url, uploads))
    kinds = {(o["kind"], o["data"]["table"]) for o in out["observations"]}
    assert {("orphaned_rows", "public.orders"), ("possible_orphaned_rows", "public.invoices"),
            ("duplicate_rows", "public.customers"), ("unexpected_nulls", "public.customers"),
            ("invalid_index", "public.customers"), ("constraint_not_validated", "public.orders"),
            ("schema_drift", "public.customers")} == kinds
    assert out["problems"] == {}, out["problems"]
    assert "ana@example.com" not in json.dumps(out) + "".join(uploads)


def test_index_columns_are_read_in_order(url):
    db = engines.connect(context(url))
    indexes = {i.name: i for i in db.schema().tables["public.customers"].indexes}
    db.close()
    assert indexes["customers_lower"].columns == ["id", "email"] and indexes["customers_lower"].valid
    assert indexes["customers_pkey"].columns == ["id"] and not indexes["customers_email"].valid


def test_the_server_refuses_writes_and_long_queries(url, monkeypatch):
    db = engines.connect(context(url))
    for sql in ("delete from orders returning id", "create table x (a int)", "select nextval('orders_id_seq')"):
        with pytest.raises(engines.QueryFailed):
            db.rows(sql)
    monkeypatch.setattr(engines, "STATEMENT_SECONDS", 1)
    with pytest.raises(engines.QueryFailed, match="too long"):
        db.rows("select pg_sleep(5)")
    assert db.rows("select count(*) from orders") == [(3,)]  # and the connection is still usable
    db.close()
