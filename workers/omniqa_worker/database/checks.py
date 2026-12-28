"""The checks. They report table and column names, counts, and the keys of affected rows. A key is only shown when it is
a number or a UUID in a column that does not look personal; no other value ever leaves the database."""

import re
from collections.abc import Callable
from typing import Any
from uuid import UUID

from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import EvidenceLevel, Severity

from .engines import Engine, QueryFailed, Sqlite
from .schema import Model, Schema, Table, conventional_parent, family, match_models

SAMPLE = 10
_PERSONAL = re.compile(r"(?i)phone|mobile|fax|ssn|social|tax|passport|card|iban|account_?n|aadhaar|national|licen[cs]e|"
                       r"birth|email|user_?name|login|(^|_)pan($|_)")


def key_column(table: Table) -> str | None:
    """The primary key, when its values may be shown."""
    if len(table.primary_key) != 1:
        return None
    return table.primary_key[0] if showable(table, table.primary_key[0]) else None


def showable(table: Table, column: str) -> bool:
    c = table.columns.get(column)
    return bool(c) and family(c.type) in ("integer", "uuid") and not _PERSONAL.search(column)


def safe_values(values: list[Any]) -> list[str]:
    """The declared type is not trusted: SQLite stores anything in any column."""
    out = []
    for v in values:
        if isinstance(v, bool) or v is None:
            continue
        if isinstance(v, int):
            out.append(str(v))
        else:
            try:
                out.append(str(UUID(str(v))))
            except ValueError:
                continue
    return out


class Checker:
    def __init__(self, db: Engine, schema: Schema, *, only: list[str], row_limit: int, expected: list[dict[str, Any]],
                 check: Callable[[], None] = lambda: None):
        self.db, self.schema, self.limit, self.check = db, schema, row_limit, check
        wanted = {t.key for name in only if (t := schema.named(name))}
        self.missing_tables = [n for n in only if not schema.named(n)]
        self.tables = [t for t in schema.tables.values() if not only or t.key in wanted]
        self.expected = expected
        self.models, self.absent, self.notes = match_models(schema, expected)
        self.models = [x for x in self.models if x.table in self.tables]
        self.found: list[Observation] = []
        self.unfinished: list[str] = []
        self.sampled: set[str] = set()
        self.queries = 0

    # ---- helpers
    def rows(self, what: str, sql: str) -> list[tuple] | None:
        """None when this one query could not be answered. The others still run."""
        self.check()
        self.queries += 1
        try:
            return self.db.rows(sql)
        except QueryFailed as e:
            self.unfinished.append(f"{what}: the query {e}")
            return None

    def part(self, table: Table, columns: list[str], where: str = "") -> str:
        """At most `limit` rows of a table."""
        names = ", ".join(self.db.q(c) for c in dict.fromkeys(columns))
        if table.rows is None or table.rows > self.limit:
            self.sampled.add(table.key)
        condition = f" where {where}" if where else ""
        return f"(select {names} from {self.db.name(table)}{condition} limit {self.limit})"  # noqa: S608 - quoted names

    def report(self, kind: str, key: str, title: str, detail: str, severity: Severity, *, table: Table, level: EvidenceLevel,
               fix: str, expected: str = "", actual: str = "", model: Model | None = None, **data: Any) -> None:
        source = [{"path": model.path, "line_start": model.line}] if model and model.path else []
        self.found.append(Observation(
            key=f"db:{kind}:{key}", kind=kind, title=title, detail=detail, severity=severity, evidence_level=level,
            reproduction=[f"Run the database check on the table {table.name}"],
            data={"check": "database", "table": table.key, "expected": expected, "actual": actual, "fix": fix,
                  "source": source, **data}))

    @staticmethod
    def keys(label: str, values: list[Any]) -> str:
        shown = safe_values(values)[:SAMPLE]
        return f" {label}: {', '.join(shown)}." if shown else ""

    # ---- relations
    def foreign_keys(self) -> None:
        for t in self.tables:
            covered = set()
            for fk in t.foreign_keys:
                covered |= {c.lower() for c in fk.columns}
                parent = self.schema.tables[fk.ref_table]
                if fk.ref_columns and len(fk.columns) == len(fk.ref_columns):
                    self._orphans(t, fk.columns, parent, fk.ref_columns, "declared")
            for column in t.columns:
                if column.lower() in covered:
                    continue
                parent, model = self._source_parent(t, column)
                if parent:
                    self._orphans(t, [column], parent, parent.primary_key, "source", model)
                elif parent := conventional_parent(self.schema, t, column):
                    self._orphans(t, [column], parent, parent.primary_key, "name")

    def _source_parent(self, t: Table, column: str) -> tuple[Table | None, Model | None]:
        for m in self.models:
            for f in m.fields if m.table is t else ():
                if f.column == column and f.foreign_key:
                    target = f.foreign_key.split(".")[0] if f.foreign_key.count(".") == 1 else f.foreign_key
                    parent = self.schema.named(target) or next(
                        (x.table for x in self.models if x.name in (f.foreign_key, f.foreign_key.split(".")[-1])), None)
                    if parent and len(parent.primary_key) == 1 and \
                            family(parent.columns[parent.primary_key[0]].type) == family(t.columns[column].type):
                        return parent, m
        return None, None

    def _orphans(self, t: Table, columns: list[str], parent: Table, refs: list[str], basis: str,
                 model: Model | None = None) -> None:
        q = self.db.q
        present = " and ".join(f"{q(c)} is not null" for c in columns)
        joined = " and ".join(f"p.{q(r)} = c.{q(c)}" for c, r in zip(columns, refs, strict=True))
        pk = key_column(t)
        part = self.part(t, columns + ([pk] if pk else []), present)
        source = f"from {part} c where not exists (select 1 from {self.db.name(parent)} p where {joined})"  # noqa: S608
        where = f"{t.name}.{', '.join(columns)}"
        counted = self.rows(f"Orphaned rows in {where}", f"select count(*) {source}")  # noqa: S608 - quoted names
        if not counted or not (count := int(counted[0][0])):
            return
        if basis != "declared":
            total = self.rows(f"Orphaned rows in {where}", f"select count(*) from {self.part(t, columns, present)} c")  # noqa: S608
            if total is None or count == int(total[0][0]):
                self.notes.append(f"{where} matches no row of {parent.name} at all, so it probably refers to something else.")
                return
        sample = ""
        if pk:
            ids = self.rows(f"Keys of orphaned rows in {where}", f"select c.{q(pk)} {source} limit {SAMPLE}")  # noqa: S608
            sample = self.keys(f"Values of {pk}", [r[0] for r in ids or []])
        reason = {"declared": f"The database declares that {where} refers to {parent.name}.",
                  "source": f"The code declares that {where} refers to {parent.name}, but the database does not enforce it.",
                  "name": f"By its name, {where} refers to {parent.name}. Neither the database nor the code says so."}[basis]
        self.report(
            "orphaned_rows" if basis == "declared" else "possible_orphaned_rows", f"{t.key}:{','.join(columns)}",
            f"Rows in {t.name} point to missing rows in {parent.name}", f"{reason} {count} checked rows have no match.{sample}",
            Severity.HIGH if basis == "declared" else Severity.MEDIUM, table=t, model=model,
            level=EvidenceLevel.DETERMINISTIC if basis == "declared" else EvidenceLevel.RUNTIME,
            expected=f"Every {where} exists in {parent.name}", actual=f"{count} rows have no match", count=count, basis=basis,
            fix="Repair or remove these rows, then add or validate a foreign key so that the database prevents new ones.")

    # ---- rules from the source
    def duplicates(self) -> None:
        for m in self.models:
            t = m.table
            for f in m.fields:
                if not f.unique or t.unique_on(f.column):
                    continue
                q, pk = self.db.q, key_column(t)
                part = self.part(t, [f.column] + ([pk] if pk else []), f"{q(f.column)} is not null")
                groups = f"select {q(f.column)} v, count(*) n from {part} c group by {q(f.column)} having count(*) > 1"  # noqa: S608
                got = self.rows(f"Duplicates in {t.name}.{f.column}", f"select count(*), sum(n) from ({groups}) g")  # noqa: S608
                if not got or not got[0][0]:
                    continue
                values, rows = int(got[0][0]), int(got[0][1])
                sample = ""
                if pk:
                    ids = self.rows(f"Keys of duplicates in {t.name}", f"select c.{q(pk)} from {part} c join ({groups}) g "  # noqa: S608
                                    f"on g.v = c.{q(f.column)} limit {SAMPLE}")
                    sample = self.keys(f"Values of {pk}", [r[0] for r in ids or []])
                self.report(
                    "duplicate_rows", f"{t.key}:{f.column}", f"{t.name}.{f.column} has duplicates",
                    f"The model {m.name} says this column is unique, but the database has no unique index on it. "
                    f"{values} values occur more than once, in {rows} rows.{sample}", Severity.HIGH, table=t, model=m,
                    level=EvidenceLevel.RUNTIME, expected=f"Each {f.column} occurs once",
                    actual=f"{values} values occur more than once", count=values,
                    fix="Merge the duplicate rows, then add a unique index.")

    def nulls(self) -> None:
        for m in self.models:
            t = m.table
            open_ = [f.column for f in m.fields if f.nullable is False and t.columns[f.column].nullable]
            if not open_:
                continue
            q = self.db.q
            counts = ", ".join(f"sum(case when {q(c)} is null then 1 else 0 end)" for c in open_)
            got = self.rows(f"Nulls in {t.name}", f"select {counts} from {self.part(t, open_)} c")  # noqa: S608
            for column, n in zip(open_, got[0] if got else (), strict=False):
                if n:
                    self.report(
                        "unexpected_nulls", f"{t.key}:{column}", f"{t.name}.{column} is empty in some rows",
                        f"The model {m.name} says this column always has a value, but the database allows null. "
                        f"{int(n)} checked rows have none.", Severity.MEDIUM, table=t, model=m, level=EvidenceLevel.RUNTIME,
                        expected=f"Every row has a {column}", actual=f"{int(n)} rows have none", count=int(n),
                        fix="Fill in the missing values, then set the column to NOT NULL.")

    # ---- the database's own rules
    def constraints(self) -> None:
        for t in self.tables:
            for name in t.unvalidated:
                self.report(
                    "constraint_not_validated", f"{t.key}:{name}", f"A rule on {t.name} is not fully enforced",
                    f"The constraint {name} was added without checking existing rows, or it is switched off, so rows may "
                    "break it.", Severity.LOW, table=t, level=EvidenceLevel.DETERMINISTIC,
                    expected="The database checked this rule for every row", actual="Not validated or not enforced",
                    fix=f"Correct the rows that break {name}, then validate or enforce it.")
        if isinstance(self.db, Sqlite):
            self._sqlite_integrity()

    def _sqlite_integrity(self) -> None:
        # SQLite does not even load CHECK rules when a file is opened read-only, and reading only comes first.
        ruled = self.rows("Tables with CHECK rules", "select count(*) from sqlite_master where type = 'table' and sql like '%check%(%'")
        if ruled and ruled[0][0]:
            self.notes.append("SQLite does not test CHECK rules on a read-only connection, so they were not checked.")
        for t in self.tables:
            got = self.rows(f"Integrity of {t.name}", f"pragma quick_check({self.db.q(t.name)})")
            broken, damaged = 0, 0
            for (message, *_rest) in got or []:
                if re.match(r"NULL value in", str(message)):
                    broken += 1
                elif message != "ok":
                    damaged += 1
            if broken:
                self.report(
                    "constraint_violated", t.key, f"Rows in {t.name} break the table's own rules",
                    f"At least {broken} rows have no value in a column that is NOT NULL.", Severity.HIGH, table=t,
                    level=EvidenceLevel.DETERMINISTIC, expected="Every row follows the table's rules",
                    actual=f"At least {broken} rows do not", count=broken,
                    fix="Correct these rows. They were written while the rule was missing or ignored.")
            if damaged:
                self.report(
                    "database_damaged", t.key, f"SQLite reports damage in {t.name}",
                    "SQLite's own integrity check failed for this table.", Severity.CRITICAL, table=t,
                    level=EvidenceLevel.DETERMINISTIC, expected="The integrity check passes",
                    actual=f"{damaged} problems", count=damaged, fix="Restore the file from a backup.")

    def indexes(self) -> None:
        for t in self.tables:
            for i in t.indexes:
                if i.valid:
                    continue
                self.report(
                    "invalid_index", f"{t.key}:{i.name}", f"The index {i.name} on {t.name} is not usable",
                    "The database marks it as invalid, which happens when building it failed. "
                    + ("Uniqueness is not guaranteed." if i.unique else "Queries do not use it."),
                    Severity.HIGH if i.unique else Severity.MEDIUM, table=t, level=EvidenceLevel.DETERMINISTIC,
                    expected="A valid index", actual="Invalid", fix=f"Drop {i.name} and build it again.")

    # ---- drift
    def drift(self) -> None:
        for m in self.absent:
            name = str(m["table"])
            t = Table(name, name)
            self.report(
                "schema_drift", f"{name}:missing", f"The table {name} is missing",
                f"The model {m['name']} uses the table {name}, which this database does not have.", Severity.MEDIUM, table=t,
                model=Model(str(m["name"]), t, [], [], str(m.get("path") or ""), int(m.get("line") or 1)),
                level=EvidenceLevel.RUNTIME, expected=f"A table named {name}", actual="No such table",
                fix="Run the missing migration, or remove the model.")
        for m in self.models:
            t, lines = m.table, []
            if m.missing:
                lines.append("Missing columns: " + ", ".join(m.missing[:20]) + ".")
            loose = [f.column for f in m.fields if f.nullable is False and t.columns[f.column].nullable]
            if loose:
                lines.append("Required in the code, but null is allowed: " + ", ".join(loose[:20]) + ".")
            strict = [f.column for f in m.fields if f.nullable is True and not t.columns[f.column].nullable]
            if strict:
                lines.append("Optional in the code, but required by the database: " + ", ".join(strict[:20]) + ".")
            open_ = [f.column for f in m.fields if f.unique and not t.unique_on(f.column)]
            if open_:
                lines.append("Unique in the code, but without a unique index: " + ", ".join(open_[:20]) + ".")
            if lines:
                self.report(
                    "schema_drift", t.key, f"The table {t.name} differs from the model {m.name}", " ".join(lines),
                    Severity.HIGH if m.missing else Severity.LOW, table=t, model=m, level=EvidenceLevel.RUNTIME,
                    expected=f"The table matches the model {m.name}", actual=" ".join(lines),
                    fix="Write a migration for the difference, or correct the model. A column that the code maps to "
                    "another name may be listed here by mistake.")

    def run(self, checks: list[str]) -> None:
        steps = {"foreign_keys": self.foreign_keys, "duplicates": self.duplicates, "nulls": self.nulls,
                 "constraints": self.constraints, "indexes": self.indexes}
        for name in checks:
            if name in steps:
                steps[name]()
        if self.expected:
            self.drift()
