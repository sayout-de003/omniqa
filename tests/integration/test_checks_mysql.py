"""The database check against a real MySQL server, which .github/workflows/ci.yml starts."""

import json
import os
from types import SimpleNamespace
from urllib.parse import urlsplit

import pymysql
import pytest
from omniqa_contracts.protocol import DatabaseCheckInput
from omniqa_worker.database import engines, handler
from omniqa_worker.redact import Redactor

ADMIN = os.environ.get("OMNIQA_TEST_MYSQL_URL", "")  # mysql://user:password@host:port
pytestmark = pytest.mark.skipif(not ADMIN, reason="needs the MySQL server of CI")
SQL = [
    "create table customers (id int auto_increment primary key, email varchar(200))",
    "create table orders (id int auto_increment primary key, customer_id int, total int, "
    "constraint orders_customer foreign key (customer_id) references customers (id))",
    "insert into customers (email) values ('ana@example.com'), ('ana@example.com'), (null)",
    "set foreign_key_checks = 0",
    "insert into orders (customer_id, total) values (1, 5), (77, 1), (null, 3)",
    "create unique index customers_both on customers (id, email)",
]
MODELS = [{"name": "Customer", "table": "customers", "path": "models.py", "line": 1, "fields": [
    {"name": "id", "type": "int", "primary_key": True}, {"name": "email", "type": "Mapped[str]", "unique": True}]}]


@pytest.fixture
def url():
    u = urlsplit(ADMIN)
    name = f"omniqa_check_{os.environ.get('PYTEST_XDIST_WORKER', 'main')}"
    c = pymysql.connect(host=u.hostname, port=u.port or 3306, user=u.username, password=u.password, autocommit=True)
    with c, c.cursor() as q:
        q.execute(f"drop database if exists {name}")
        q.execute(f"create database {name}")
        q.execute(f"use {name}")
        for sql in SQL:
            q.execute(sql)
        yield u._replace(path=f"/{name}").geturl()
        q.execute(f"drop database {name}")


def context(url, uploads):
    return SimpleNamespace(
        input=DatabaseCheckInput(engine="mysql", expected_models=MODELS), secrets={"database_url": url},
        policy=SimpleNamespace(network=SimpleNamespace(allow_private=True)), redactor=Redactor(), check_cancelled=lambda: None,
        event=lambda *a, **k: None, upload_json=lambda kind, value, label: uploads.append(json.dumps(value, default=str)) or "ev1")


def test_finds_real_problems_without_leaking_values(url):
    uploads = []
    out = handler.check(context(url, uploads))
    kinds = {(o["kind"], o["data"]["table"]) for o in out["observations"]}
    assert {("orphaned_rows", "orders"), ("duplicate_rows", "customers"), ("unexpected_nulls", "customers")} <= kinds, kinds
    assert out["problems"] == {}, out["problems"]
    assert "ana@example.com" not in json.dumps(out) + "".join(uploads)


def test_the_schema_is_read_and_the_server_refuses_writes_and_long_queries(url, monkeypatch):
    monkeypatch.setattr(engines, "STATEMENT_SECONDS", 1)
    db = engines.connect(context(url, []))
    tables = db.schema().tables
    assert tables["orders"].primary_key == ["id"] and tables["orders"].foreign_keys[0].name == "orders_customer"
    assert {i.name: i.columns for i in tables["customers"].indexes}["customers_both"] == ["id", "email"]
    for sql in ("delete from orders", "insert into orders (total) values (1)", "create table x (a int)"):
        with pytest.raises(engines.QueryFailed):
            db.rows(sql)
    with pytest.raises(engines.QueryFailed, match="too long"):
        db.rows("select count(*) from information_schema.columns a, information_schema.columns b, information_schema.columns c")
    assert db.rows("select count(*) from orders") == [(3,)]  # and the connection is still usable
    db.close()
