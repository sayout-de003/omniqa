"""The database's structure in one shape for every engine, and how it is matched with models found in source."""

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Column:
    name: str
    type: str
    nullable: bool


@dataclass
class ForeignKey:
    name: str
    columns: list[str]
    ref_table: str  # key of Schema.tables
    ref_columns: list[str]


@dataclass
class Index:
    name: str
    columns: list[str]
    unique: bool = False
    valid: bool = True
    partial: bool = False  # covers only some rows, or an expression


@dataclass
class Table:
    key: str  # schema.name, or name when the engine has one schema
    name: str
    schema: str = ""
    columns: dict[str, Column] = field(default_factory=dict)
    primary_key: list[str] = field(default_factory=list)
    foreign_keys: list[ForeignKey] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    unvalidated: list[str] = field(default_factory=list)  # constraints the database does not vouch for
    rows: int | None = None  # the engine's own estimate

    def unique_on(self, column: str) -> bool:
        return self.primary_key == [column] or any(
            i.unique and i.valid and not i.partial and i.columns == [column] for i in self.indexes)


@dataclass
class Schema:
    tables: dict[str, Table] = field(default_factory=dict)

    def named(self, name: str) -> Table | None:
        """By key, else by plain name if that is unambiguous."""
        if name in self.tables:
            return self.tables[name]
        hits = [t for t in self.tables.values() if t.name.lower() == name.lower().rsplit(".", 1)[-1]]
        return hits[0] if len(hits) == 1 else None


def family(type_: str) -> str:
    t = type_.lower()
    if re.search(r"^(tiny|small|medium|big)?(int|serial)|^integer|^(small|big)?serial|^number$", t):
        return "integer"
    if "uuid" in t:
        return "uuid"
    if re.search(r"char|text|clob|enum|citext", t):
        return "text"
    if re.search(r"numeric|decimal|real|double|float", t):
        return "decimal"
    return "other"


def snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def plurals(word: str) -> list[str]:
    out = [word, word + "s", word + "es"]
    if word.endswith("y"):
        out.append(word[:-1] + "ies")
    if word.endswith("s"):
        out.append(word[:-1])
    return out


def conventional_parent(schema: Schema, table: Table, column: str) -> Table | None:
    """customer_id -> customers. Only when the target is clear: one table, with one key column of a matching type."""
    m = re.fullmatch(r"(\w+?)_?[iI][dD]", column)
    if not m or not (column.endswith("_id") or column.endswith("Id")):
        return None
    base = snake(m[1])
    if any(c in table.columns for c in (f"{base}_type", f"{m[1]}Type")):  # one column for several target tables
        return None
    if base == "parent":
        parent = table
    else:
        hits = [t for t in schema.tables.values() if t.schema == table.schema and snake(t.name) in plurals(base)]
        if len(hits) != 1:
            return None
        parent = hits[0]
    if len(parent.primary_key) != 1:
        return None
    key = parent.columns.get(parent.primary_key[0])
    same = key and family(key.type) == family(table.columns[column].type) != "other"
    return parent if same else None


# ---------------------------------------------------------------- models found in source
@dataclass
class ModelField:
    column: str
    nullable: bool | None  # None = the source does not say
    unique: bool
    foreign_key: str | None


@dataclass
class Model:
    name: str
    table: Table
    fields: list[ModelField]
    missing: list[str]
    path: str
    line: int


def declared_nullable(f: dict[str, Any]) -> bool | None:
    kind = str(f.get("type") or "")
    if f.get("primary_key"):
        return False
    for k in ("nullable", "null"):
        if isinstance(f.get(k), bool):
            return f[k]
    if kind.startswith("Mapped["):
        return "None" in kind or "Optional" in kind
    if re.search(r"\bNone\b|Optional\[", kind):
        return True
    # A Django field without null=True is NOT NULL.
    if re.fullmatch(r"[A-Z]\w+Field|ForeignKey", kind) and kind != "ManyToManyField":
        return False
    return None


def _table_for(schema: Schema, m: dict[str, Any]) -> Table | None:
    if m.get("table"):
        return schema.named(str(m["table"]))
    base = snake(str(m["name"]))
    names = {*plurals(base), base.replace("_", "")}
    hits = [t for t in schema.tables.values() if snake(t.name) in names]
    if not hits:  # Django: <app>_<model>
        hits = [t for t in schema.tables.values() if t.name.lower().endswith("_" + base.replace("_", ""))]
    return hits[0] if len(hits) == 1 else None


def _column_for(table: Table, name: str) -> str | None:
    lower = {c.lower(): c for c in table.columns}
    return next((lower[n] for n in (name.lower(), f"{name.lower()}_id", snake(name), f"{snake(name)}_id") if n in lower), None)


def match_models(schema: Schema, expected: list[dict[str, Any]]) -> tuple[list[Model], list[dict[str, Any]], list[str]]:
    """(models with their table, models whose named table is missing, limits to disclose)"""
    found, absent, notes = [], [], []
    # Migrations describe the past: a column in one of them may have been dropped since.
    current = [m for m in expected if not re.search(r"(^|/)(migrations?|migrate|alembic|versions)/", str(m.get("path") or ""))]
    if len(current) < len(expected):
        notes.append("Table definitions in migrations were not compared, because later migrations may change them.")
    seen: set[str] = set()
    for m in current:
        table = _table_for(schema, m)
        if table is None:
            if m.get("table"):
                absent.append(m)
            continue
        if table.key in seen:
            continue
        seen.add(table.key)
        fields, missing = [], []
        for f in m.get("fields", []):
            if str(f.get("type") or "") in ("ManyToManyField", "GenericForeignKey", "GenericRelation"):
                continue
            column = _column_for(table, str(f["name"]))
            if column is None:
                missing.append(str(f["name"]))
            else:
                fields.append(ModelField(column, declared_nullable(f), bool(f.get("unique")),
                                         str(f["foreign_key"]) if f.get("foreign_key") else None))
        found.append(Model(str(m["name"]), table, fields, missing, str(m.get("path") or ""), int(m.get("line") or 1)))
    if absent and len(absent) > len(found):
        notes.append(f"{len(absent)} tables named in the source are not in this database. It looks like the source "
                     "uses another database, so missing tables were not reported.")
        absent = []
    return found, absent, notes
