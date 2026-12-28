"""Scenarios from a GraphQL schema. Validation errors and result types are part of the GraphQL specification."""

import json
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.scenario import Assertion, ScenarioSpec

from ..knowledge_graph.capabilities import of_graphql
from .build import UNIQUE, check, no_5xx, request, spec

if TYPE_CHECKING:
    from .generators import Facts

MAX_OPERATIONS = 30
HEADERS = {"Accept": "application/json", "apollo-require-preflight": "true"}
_SCALARS = {"Int": "integer", "Float": "number", "String": "string", "Boolean": "boolean", "ID": None}
_WRONG = {"Int": '"text"', "Float": '"text"', "Boolean": '"text"', "String": "12345", "ID": "{ no: 1 }"}
_PERSONAL = re.compile(r"^(me|viewer|my|current|own)|admin|account|profile|order|invoice|payment|message|secret|token|audit|users?$", re.I)
_CREATES = re.compile(r"^(create|add|new|insert)", re.I)
_DELETES = re.compile(r"delete|remove|destroy|purge|drop|revoke|clear", re.I)


def unwrap(t: dict[str, Any]) -> tuple[str, str, bool, bool]:
    """(kind, name, is a list, is required)"""
    required, listed = t.get("kind") == "NON_NULL", False
    while t.get("ofType"):
        listed = listed or t["kind"] == "LIST"
        t = t["ofType"]
    return t.get("kind") or "", t.get("name") or "", listed, required


class Schema:
    def __init__(self, raw: dict[str, Any]):
        self.types = {t.get("name"): t for t in raw.get("types") or [] if isinstance(t, dict)}
        self.roots = {kind: (raw.get(f"{kind}Type") or {}).get("name") for kind in ("query", "mutation")}

    def operations(self) -> Iterator[tuple[str, dict[str, Any]]]:
        for kind, root in self.roots.items():
            for f in (self.types.get(root) or {}).get("fields") or []:
                if not f["name"].startswith("_"):
                    yield kind, f

    def required(self, args: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [a for a in args if unwrap(a["type"])[3] and a.get("defaultValue") is None]

    def selection(self, type_name: str, depth: int = 0) -> str | None:
        """Plain fields of a type, and one level of the objects inside. Empty for a scalar, None when nothing can be chosen."""
        t = self.types.get(type_name) or {}
        if t.get("kind") in ("SCALAR", "ENUM"):
            return ""
        names, nested = [], []
        for f in t.get("fields") or []:
            if self.required(f.get("args") or []):
                continue
            kind, name, *_ = unwrap(f["type"])
            if kind in ("SCALAR", "ENUM"):
                names.append(f["name"])
            elif depth < 2 and kind == "OBJECT":
                nested.append((f["name"], name))
        if not names or type_name.endswith("Connection"):
            names += [f"{n} {s}" for n, k in nested[:2] if (s := self.selection(k, depth + 1))]
        return "{ " + " ".join(names[:12]) + " }" if names else ("{ __typename }" if t else None)

    def literal(self, t: dict[str, Any], name: str = "", depth: int = 0) -> str | None:
        """A valid value in GraphQL notation, or None when it cannot be known."""
        kind, type_name, listed, _ = unwrap(t)
        if kind == "ENUM":
            values = (self.types.get(type_name) or {}).get("enumValues") or []
            out = values[0]["name"] if values else None
        elif kind == "INPUT_OBJECT":
            if depth > 3:
                return None
            parts = []
            for f in self.required((self.types.get(type_name) or {}).get("inputFields") or []):
                v = self.literal(f["type"], f["name"], depth + 1)
                if v is None:
                    return None
                parts.append(f"{f['name']}: {v}")
            out = "{ " + ", ".join(parts) + " }"
        elif type_name in ("Int", "Float"):
            out = "1"
        elif type_name == "Boolean":
            out = "false"
        elif type_name == "String":
            email, secret = "email" in name.lower(), "password" in name.lower()
            out = json.dumps(f"omniqa-{UNIQUE}@example.com" if email else f"Omniqa-9!{UNIQUE}" if secret else f"Omniqa {UNIQUE}")
        else:  # an ID names a record nobody knows; custom scalars have rules that the schema does not tell
            return None
        return f"[{out}]" if listed and out is not None else out

    def json_schema(self, t: dict[str, Any], depth: int = 0) -> dict[str, Any]:
        if t.get("kind") == "NON_NULL":
            return self.json_schema(t["ofType"], depth) | {"x-required": True}
        if t.get("kind") == "LIST":
            out: dict[str, Any] = {"type": "array", "items": self._plain(self.json_schema(t["ofType"], depth))}
        elif t.get("kind") == "ENUM":
            out = {"enum": [v["name"] for v in (self.types.get(t["name"]) or {}).get("enumValues") or []]}
        elif t.get("kind") == "OBJECT" and depth < 3:
            fields = (self.types.get(t["name"]) or {}).get("fields") or []
            out = {"type": "object", "properties": {f["name"]: self._plain(self.json_schema(f["type"], depth + 1)) for f in fields}}
        else:
            kind = _SCALARS.get(t.get("name") or "")
            return {"type": kind} if kind else {}
        return out

    @staticmethod
    def _plain(s: dict[str, Any]) -> dict[str, Any]:
        """Null is allowed unless the type says otherwise."""
        required = s.pop("x-required", False)
        return s if required or not s else {"anyOf": [s, {"type": "null"}]}


def graphql_scenarios(f: "Facts") -> Iterator[ScenarioSpec]:
    raw, url = f.bundle.graphql, f.bundle.graphql_url
    if not isinstance(raw, dict) or not url:
        return
    schema = Schema(raw)
    ordinary = [r for r in f.roles if r not in f.admins]
    role = next(iter(ordinary or f.roles), None)
    refused = check("json_path", "The server reports an error", "specified", S.MEDIUM, expression="errors", op="exists")

    def send(key: str, title: str, query: str, *asserts: Assertion, who: str | None = role, category: T = T.API, **kw: Any) -> ScenarioSpec:
        kw = {"feature_key": "area.graphql", "adapter": "api", "user_role": who, **kw}
        return spec(f"graphql.{key}", title, category, [request(
            "POST", url, title, no_5xx(), *asserts, json_body={"query": query}, headers=dict(HEADERS), auth_role=who)], **kw)

    yield send("unknown_field", "GraphQL reports a field that does not exist", "{ omniqaNoSuchField }", refused, category=T.NEGATIVE)
    operations = sorted(schema.operations(), key=lambda x: (x[0] != "query", bool(_DELETES.search(x[1]["name"]))))
    for kind, op in operations[:MAX_OPERATIONS]:
        name, args = op["name"], op.get("args") or []
        chosen = schema.selection(unwrap(op["type"])[1])
        if chosen is None:
            continue
        offer = of_graphql(kind, name)
        common: dict[str, Any] = {"mutates_state": kind == "mutation", "feature_key": offer.key if offer else "area.graphql",
                                  "destructive": bool(kind == "mutation" and _DELETES.search(name))}

        def query(given: dict[str, str], kind=kind, name=name, chosen=chosen) -> str:
            listed = ", ".join(f"{k}: {v}" for k, v in given.items())
            return f"{kind} {{ {name}{f'({listed})' if listed else ''} {chosen} }}"

        need = schema.required(args)
        values = {a["name"]: schema.literal(a["type"], a["name"]) for a in need}
        known = {k: v for k, v in values.items() if v is not None}
        complete = len(known) == len(values)
        if complete and (kind == "query" or _CREATES.search(name)):
            shape = {"type": "object", "properties": {"data": {"anyOf": [{"type": "null"}, {
                "type": "object", "properties": {name: schema._plain(schema.json_schema(op["type"]))}}]}}}
            yield send(f"{name}.valid", f"GraphQL {name} answers a valid {kind}", query(known), check(
                           "json_path", "No error is reported", severity=S.MEDIUM, expression="errors", op="exists", value=False),
                       check("json_schema", "The result has the types that the schema states", "specified", S.MEDIUM, json_schema=shape),
                       priority=2, risk=S.HIGH, **common)
        if need:
            left_out = need[0]["name"]
            given = {k: v for k, v in known.items() if k != left_out}
            yield send(f"{name}.missing_{left_out}", f"GraphQL {name} reports a missing {left_out}", query(given), refused,
                       category=T.NEGATIVE, **common)
        typed = next((a for a in args if (t := unwrap(a["type"]))[1] in _WRONG and not t[2]), None)
        if typed:
            bad = known | {typed["name"]: _WRONG[unwrap(typed["type"])[1]]}
            yield send(f"{name}.type_{typed['name']}", f"GraphQL {name} reports a wrong type in {typed['name']}", query(bad), refused,
                       category=T.NEGATIVE, **common)
        if kind == "query" and complete and role and _PERSONAL.search(name):
            _, type_name, listed, _ = unwrap(op["type"])
            first = next((x["name"] for x in (schema.types.get(type_name) or {}).get("fields") or []
                          if unwrap(x["type"])[0] in ("SCALAR", "ENUM") and not schema.required(x.get("args") or [])), None)
            if first:
                yield send(f"{name}.anonymous", f"GraphQL {name} gives no data without sign-in", query(known), check(
                               "json_path", "No record is returned", severity=S.HIGH, op="exists", value=False,
                               expression=f"data.{name}{'.0' if listed else ''}.{first}"),
                           who=None, category=T.AUTHORIZATION, priority=1, risk=S.HIGH, **common)
