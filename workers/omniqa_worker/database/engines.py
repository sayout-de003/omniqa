"""Connections that cannot write, for PostgreSQL, MySQL and SQLite.

The server refuses writes, whatever SQL we send: every PostgreSQL and MySQL query runs in its own READ ONLY
transaction, and SQLite opens the file with mode=ro and query_only. Each query has a time limit.
"""

import contextlib
import ipaddress
import socket
import sqlite3
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from ..errors import EnvironmentFailure, PolicyBlocked, WorkerError
from ..proxy import address_allowed
from .schema import Column, ForeignKey, Index, Schema, Table

STATEMENT_SECONDS = 15
MAX_TABLES = 500


class QueryFailed(Exception):
    """One query did not finish. The text is ours: a driver's message can quote data."""


@dataclass(frozen=True)
class Dsn:
    engine: str
    path: str  # database name, or the SQLite file
    host: str = ""
    port: int = 0
    user: str = ""
    password: str = ""
    sslmode: str = ""


def parse_dsn(url: str) -> Dsn:
    """Our own parser. A driver's would accept options that read local files or change the session."""
    try:
        u = urlsplit(url.strip())
        engine = {"postgresql": "postgresql", "postgres": "postgresql", "mysql": "mysql", "mariadb": "mysql",
                  "sqlite": "sqlite"}[u.scheme.split("+")[0].lower()]
        if engine == "sqlite":
            return Dsn(engine, unquote(u.path)[1:])
        host, port = u.hostname or "", u.port or (5432 if engine == "postgresql" else 3306)
        name = unquote(u.path.strip("/"))
    except (KeyError, ValueError):
        raise PolicyBlocked("The connection string is not valid") from None
    if not host or not name or "/" in unquote(host) or "," in host:
        raise PolicyBlocked("The connection string needs one host and a database name")
    options = dict(parse_qsl(u.query))
    if set(options) - {"sslmode"}:
        raise PolicyBlocked("The connection string has options that are not allowed")
    return Dsn(engine, name, host, port, unquote(u.username or ""), unquote(u.password or ""), options.get("sslmode", ""))


def pin(dsn: Dsn, allow_private: bool) -> str:
    """Resolve once, check the address, and connect to exactly that address."""
    try:
        found = list(dict.fromkeys(i[4][0] for i in socket.getaddrinfo(dsn.host, dsn.port, type=socket.SOCK_STREAM)))
    except OSError:
        raise EnvironmentFailure("The database host name cannot be resolved") from None
    if not found or not all(address_allowed(a, allow_private) for a in found):
        raise PolicyBlocked("The database has a private or reserved address. Check it with a local agent")
    return found[0]


def _loopback(address: str) -> bool:
    return ipaddress.ip_address(address.split("%", 1)[0]).is_loopback


class Engine:
    quote_char = '"'

    def q(self, name: str) -> str:
        c = self.quote_char
        return c + name.replace(c, c + c) + c

    def name(self, t: Table) -> str:
        return f"{self.q(t.schema)}.{self.q(t.name)}" if t.schema else self.q(t.name)

    def rows(self, sql: str) -> list[tuple]:
        raise NotImplementedError

    def schema(self) -> Schema:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


def _group(rows: list[tuple]) -> dict[Any, list[tuple]]:
    out: dict[Any, list[tuple]] = {}
    for key, *rest in rows:
        out.setdefault(key, []).append(tuple(rest))
    return out


# ---------------------------------------------------------------- PostgreSQL
class Postgres(Engine):
    def __init__(self, dsn: Dsn, address: str):
        import certifi
        import psycopg

        self._error = psycopg.Error
        self._timeout = (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable)
        mode = dsn.sslmode or ("prefer" if not ipaddress.ip_address(address.split("%", 1)[0]).is_global else "require")
        extra = {"sslrootcert": certifi.where()} if mode == "verify-full" else {}
        try:
            self.conn = psycopg.connect(
                host=dsn.host, hostaddr=address, port=dsn.port, dbname=dsn.path, user=dsn.user, password=dsn.password,
                sslmode=mode, connect_timeout=10, application_name="omniqa-check", gssencmode="disable",
                target_session_attrs="any", autocommit=False, **extra)
        except psycopg.Error as e:
            raise EnvironmentFailure(_connect_reason(getattr(e, "sqlstate", None))) from None
        self.conn.read_only = True  # BEGIN READ ONLY, enforced by the server
        if self.rows("show transaction_read_only") != [("on",)]:
            self.close()
            raise PolicyBlocked("The database did not accept a read-only transaction, so nothing was checked")

    def rows(self, sql: str) -> list[tuple]:
        try:
            with self.conn.cursor() as c:
                # SET LOCAL works behind connection poolers, where startup options are dropped.
                c.execute(f"set local statement_timeout = '{STATEMENT_SECONDS}s'")
                c.execute("set local lock_timeout = '2s'")
                c.execute(sql)
                return c.fetchall()
        except self._timeout:
            raise QueryFailed("took too long") from None
        except self._error as e:
            if self.conn.closed or self.conn.broken:
                raise EnvironmentFailure("The connection to the database was lost") from None
            raise QueryFailed("was refused" if e.sqlstate == "42501" else f"failed with error {e.sqlstate}") from None
        finally:
            if not self.conn.closed:
                with contextlib.suppress(self._error):
                    self.conn.rollback()  # a long transaction would hold back the customer's vacuum

    def schema(self) -> Schema:
        user_tables = ("c.relkind in ('r', 'p') and not c.relispartition and n.nspname !~ '^pg_' "
                       "and n.nspname <> 'information_schema' and has_table_privilege(c.oid, 'select')")
        columns = _group(self.rows(f"""
            select c.oid::bigint, n.nspname::text, c.relname::text, c.reltuples::bigint, a.attname::text,
                   format_type(a.atttypid, a.atttypmod), not a.attnotnull
            from pg_class c join pg_namespace n on n.oid = c.relnamespace
            join pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
            where {user_tables} order by n.nspname, c.relname, a.attnum"""))  # noqa: S608 - no outside input
        out, keys = Schema(), {}
        for oid, cols in list(columns.items())[:MAX_TABLES]:
            schema, name, estimate = cols[0][:3]
            t = Table(f"{schema}.{name}", name, schema, rows=estimate if estimate >= 0 else None)
            t.columns = {c[3]: Column(c[3], c[4], c[5]) for c in cols}
            out.tables[t.key] = keys[oid] = t
        names = """array(select a.attname::text from unnest({cols}) with ordinality k(n, i)
                   join pg_attribute a on a.attrelid = {rel} and a.attnum = k.n order by k.i)"""
        for oid, name, kind, valid, target, cols, refs in self.rows(f"""
                select con.conrelid::bigint, con.conname::text, con.contype::text, con.convalidated, con.confrelid::bigint,
                       {names.format(cols='con.conkey', rel='con.conrelid')},
                       {names.format(cols='con.confkey', rel='con.confrelid')}
                from pg_constraint con where con.conrelid <> 0 order by con.conname"""):  # noqa: S608
            if oid not in keys:
                continue
            if kind == "p":
                keys[oid].primary_key = cols
            elif kind == "f" and target in keys:
                keys[oid].foreign_keys.append(ForeignKey(name, cols, keys[target].key, refs))
            if not valid:
                keys[oid].unvalidated.append(name)
        for oid, name, unique, valid, partial, cols in self.rows(f"""
                select i.indrelid::bigint, c.relname::text, i.indisunique, i.indisvalid,
                       i.indpred is not null or i.indexprs is not null,
                       {names.format(cols='(i.indkey::int2[])[0:i.indnkeyatts - 1]', rel='i.indrelid')}
                from pg_index i join pg_class c on c.oid = i.indexrelid order by c.relname"""):  # noqa: S608
            if oid in keys:
                keys[oid].indexes.append(Index(name, cols, unique, valid, partial))
        return out

    def close(self) -> None:
        self.conn.close()


def _connect_reason(state: str | None) -> str:
    if state and state.startswith("28"):
        return "The database refused the user name or password"
    if state == "3D000":
        return "The database name does not exist on this server"
    return "The database cannot be reached, or it refused the connection"


# ---------------------------------------------------------------- MySQL and MariaDB
class MySql(Engine):
    quote_char = "`"

    def __init__(self, dsn: Dsn, address: str):
        import pymysql

        self._error = pymysql.err.Error
        tls = None
        if dsn.sslmode != "disable" and (dsn.sslmode or not _loopback(address)):
            tls = ssl.create_default_context()
            if dsn.sslmode != "verify-full":  # encrypted without proof of identity, as sslmode=require means
                tls.check_hostname, tls.verify_mode = False, ssl.CERT_NONE
        try:
            self.conn = pymysql.connect(
                host=dsn.host, port=dsn.port, user=dsn.user, password=dsn.password, database=dsn.path, ssl=tls,
                connect_timeout=10, read_timeout=STATEMENT_SECONDS + 10, write_timeout=10, local_infile=False,
                autocommit=True, defer_connect=True, charset="utf8mb4")
            self.conn.connect(socket.create_connection((address, dsn.port), 10))
            # A server without TLS is accepted silently by the driver. Only a private one may be.
            if (dsn.sslmode or ipaddress.ip_address(address.split("%", 1)[0]).is_global) and tls and \
                    not isinstance(self.conn._sock, ssl.SSLSocket):
                self.conn.close()
                raise PolicyBlocked("The database does not offer an encrypted connection")
        except (pymysql.err.Error, OSError) as e:
            code = e.args[0] if isinstance(e, pymysql.err.Error) and e.args else None
            raise EnvironmentFailure({1045: "The database refused the user name or password",
                                      1049: "The database name does not exist on this server"}.get(
                code, "The database cannot be reached, or it refused the connection")) from None
        try:
            with self.conn.cursor() as c:
                c.execute("set session transaction read only")
                c.execute("select version()")
                self.mariadb = "mariadb" in str(c.fetchone()[0]).lower()
                c.execute(f"set session max_statement_time = {STATEMENT_SECONDS}" if self.mariadb else
                          f"set session max_execution_time = {STATEMENT_SECONDS * 1000}")
        except self._error:
            self.close()
            raise PolicyBlocked("The database did not accept a read-only session, so nothing was checked") from None

    def rows(self, sql: str) -> list[tuple]:
        try:
            with self.conn.cursor() as c:
                c.execute("start transaction read only")
                try:
                    c.execute(sql)
                    return list(c.fetchall())
                finally:
                    c.execute("rollback")
        except self._error as e:
            code = e.args[0] if e.args else 0
            if code in (0, 2006, 2013):
                raise EnvironmentFailure("The connection to the database was lost") from None
            if code in (1317, 1969, 3024):
                raise QueryFailed("took too long") from None
            raise QueryFailed("was refused" if code in (1142, 1143, 1227) else f"failed with error {code}") from None

    def schema(self) -> Schema:
        out = Schema()
        cols = _group(self.rows("""
            select c.table_name, c.column_name, c.column_type, c.is_nullable, t.table_rows
            from information_schema.columns c join information_schema.tables t
              on t.table_schema = c.table_schema and t.table_name = c.table_name
            where c.table_schema = database() and t.table_type = 'BASE TABLE'
            order by c.table_name, c.ordinal_position"""))
        for name, found in list(cols.items())[:MAX_TABLES]:
            out.tables[name] = Table(name, name, rows=found[0][3], columns={
                c: Column(c, str(kind), nullable == "YES") for c, kind, nullable, _ in found})
        for table, parts in _group(self.rows("""
                select table_name, index_name, non_unique, column_name, sub_part from information_schema.statistics
                where table_schema = database() order by table_name, index_name, seq_in_index""")).items():
            if table not in out.tables:
                continue
            for index, items in _group(parts).items():
                columns = [c for _, c, _ in items if c]
                if index == "PRIMARY":
                    out.tables[table].primary_key = columns
                else:
                    partial = any(c is None or prefix for _, c, prefix in items)
                    out.tables[table].indexes.append(Index(index, columns, not int(items[0][0]), partial=partial))
        for table, parts in _group(self.rows("""
                select table_name, constraint_name, column_name, referenced_table_name, referenced_column_name
                from information_schema.key_column_usage
                where table_schema = database() and referenced_table_schema = database()
                order by table_name, constraint_name, ordinal_position""")).items():
            for name, items in _group(parts).items() if table in out.tables else ():
                if items[0][1] in out.tables:
                    out.tables[table].foreign_keys.append(
                        ForeignKey(name, [i[0] for i in items], items[0][1], [i[2] for i in items]))
        if not self.mariadb:
            with contextlib.suppress(QueryFailed):  # the column exists since MySQL 8.0.16
                for table, name in self.rows("""
                        select table_name, constraint_name from information_schema.table_constraints
                        where table_schema = database() and constraint_type = 'CHECK' and enforced = 'NO'"""):
                    if table in out.tables:
                        out.tables[table].unvalidated.append(name)
        return out

    def close(self) -> None:
        with contextlib.suppress(self._error, OSError):
            self.conn.close()


# ---------------------------------------------------------------- SQLite
class Sqlite(Engine):
    def __init__(self, path: Path, check: Callable[[], None]):
        if not path.is_file():
            raise EnvironmentFailure("The SQLite file does not exist on the agent's computer")
        self._deadline, self._stopped = 0.0, None

        def tick() -> int:
            try:
                check()
            except WorkerError as e:  # an exception cannot cross the C library, so it is raised again in rows()
                self._stopped = e
                return 1
            return time.monotonic() > self._deadline

        try:
            self.conn = sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=2, isolation_level=None)
            self.conn.execute("pragma query_only = on")
            self.conn.execute("pragma trusted_schema = off")  # functions hidden in a view or index are not run
        except sqlite3.Error:
            raise EnvironmentFailure("The SQLite file cannot be opened") from None
        self.conn.set_progress_handler(tick, 20_000)
        try:
            self.rows("select count(*) from sqlite_master")
        except QueryFailed:
            self.close()
            raise EnvironmentFailure("The file is not a readable SQLite database") from None

    def rows(self, sql: str) -> list[tuple]:
        self._deadline = time.monotonic() + STATEMENT_SECONDS
        try:
            return self.conn.execute(sql).fetchall()
        except sqlite3.Error as e:
            if self._stopped:
                raise self._stopped from None
            slow = getattr(e, "sqlite_errorname", "") == "SQLITE_INTERRUPT"
            raise QueryFailed("took too long" if slow else "failed") from None

    def schema(self) -> Schema:
        out = Schema()
        names = [r[0] for r in self.rows("select name from sqlite_master where type = 'table' and name not like 'sqlite\\_%' "
                                         "escape '\\' and sql not like 'create virtual%' order by name")]
        for name in names[:MAX_TABLES]:
            info = self.rows(f"pragma table_info({self.q(name)})")
            t = Table(name, name)
            # An INTEGER PRIMARY KEY can never be null, although table_info reports it as nullable.
            t.columns = {c[1]: Column(c[1], c[2] or "", not c[3] and not c[5]) for c in info}
            t.primary_key = [c[1] for c in sorted((c for c in info if c[5]), key=lambda c: c[5])]
            for row in self.rows(f"pragma index_list({self.q(name)})"):
                parts = self.rows(f"pragma index_info({self.q(row[1])})")
                expression = any(p[2] is None for p in parts)
                t.indexes.append(Index(row[1], [p[2] for p in parts if p[2]], bool(row[2]),
                                       partial=bool(row[4]) or expression))
            out.tables[name] = t
        lower = {n.lower(): n for n in out.tables}
        for t in out.tables.values():
            for number, parts in _group(self.rows(f"pragma foreign_key_list({self.q(t.name)})")).items():
                parts.sort(key=lambda p: p[0])
                target = out.tables.get(lower.get(parts[0][1].lower(), ""))
                if target is None:
                    continue
                refs = [p[3] for p in parts]
                t.foreign_keys.append(ForeignKey(f"foreign key {number + 1}", [p[2] for p in parts], target.key,
                                                 target.primary_key if None in refs else refs))
        return out

    def close(self) -> None:
        self.conn.close()


def connect(ctx) -> Engine:
    """Opens the job's database. Only a local agent may reach private addresses or files."""
    url = ctx.secrets.get("database_url")
    if not url:
        raise EnvironmentFailure("The job came without a database connection")
    dsn = parse_dsn(url)
    if dsn.password:
        ctx.redactor.add_secret(dsn.password)
    private = ctx.policy.network.allow_private
    if dsn.engine == "sqlite":
        if not private:
            raise PolicyBlocked("SQLite files are only read by a local agent")
        return Sqlite(ctx.allow_local_path(dsn.path), ctx.check_cancelled)
    if not private and dsn.sslmode == "disable":
        raise PolicyBlocked("A database on the internet needs an encrypted connection")
    address = pin(dsn, private)
    return Postgres(dsn, address) if dsn.engine == "postgresql" else MySql(dsn, address)
