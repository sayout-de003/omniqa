"""Scenarios from an OpenAPI 3 or Swagger 2 document. What the document states is a `specified` oracle."""

import json
import re
from collections.abc import Iterator
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.scenario import Extract, ScenarioSpec, Step, WaitFor

from ..knowledge_graph.capabilities import of_endpoint
from ..knowledge_graph.paths import area, is_admin
from .build import UNIQUE, check, no_5xx, request, slug, spec
from .violations import cases, core, names_record, query_cases

if TYPE_CHECKING:
    from .generators import Facts

METHODS = ("get", "post", "put", "patch", "delete")
_PAGING = re.compile(r"^(page|limit|offset|per_page|page_size|size|skip|take|cursor)$", re.I)
_SORT = re.compile(r"^(sort|order|order_by|sort_by|ordering)$", re.I)


class Doc:
    def __init__(self, raw: dict[str, Any]):
        self.raw = raw
        server = next((x.get("url", "") for x in raw.get("servers") or [] if isinstance(x, dict)), "") or raw.get("basePath") or ""
        self.prefix = urlsplit(server).path.rstrip("/")
        # A document that never mentions security says nothing about who may call it. That is not the same as public.
        self.states_security = "security" in raw or any(
            isinstance(op, dict) and "security" in op for item in (raw.get("paths") or {}).values() if isinstance(item, dict)
            for op in item.values())

    def deref(self, node: Any) -> Any:
        for _ in range(10):
            if not isinstance(node, dict) or "$ref" not in node:
                return node
            target: Any = self.raw
            for part in str(node["$ref"]).removeprefix("#/").split("/"):
                target = target.get(part.replace("~1", "/").replace("~0", "~"), {}) if isinstance(target, dict) else {}
            node = target
        return {}

    def inline(self, node: Any, depth: int = 0) -> Any:
        """A self-contained schema for the worker. Recursion ends in `{}`, which accepts anything."""
        node = self.deref(node)
        if depth > 6 or not isinstance(node, dict):
            return node if not isinstance(node, dict) else {}
        out = {}
        for k, v in node.items():
            if k == "properties" and isinstance(v, dict):
                out[k] = {n: self.inline(x, depth + 1) for n, x in v.items()}
            elif k in ("items", "additionalProperties", "not") and isinstance(v, dict):
                out[k] = self.inline(v, depth + 1)
            elif k in ("allOf", "anyOf", "oneOf") and isinstance(v, list):
                out[k] = [self.inline(x, depth + 1) for x in v]
            elif k in ("type", "required", "enum", "const", "additionalProperties", "minimum", "maximum", "minLength", "maxLength",
                       "pattern", "format", "nullable", "exclusiveMinimum", "exclusiveMaximum", "minItems", "maxItems"):
                out[k] = v
        if out.pop("nullable", False):  # OpenAPI 3.0 form of a null type
            return {"anyOf": [out, {"type": "null"}]}
        return out

    def least(self, schema: Any) -> Any:
        """The smallest valid example. For a record that a test only needs: a defect in an optional field would otherwise
        stop every such test, and hide what they look for."""
        return self.example(schema, least=True) or self.example(schema)

    def example(self, schema: Any, name: str = "", depth: int = 0, least: bool = False) -> Any:
        s = self.deref(schema)
        if not isinstance(s, dict) or depth > 6:
            return None
        for k in ("example", "default", "const"):
            if s.get(k) is not None and not isinstance(s[k], str):
                return s[k]
        if s.get("enum"):
            return s["enum"][0]
        if s.get("allOf"):
            merged: dict[str, Any] = {}
            for part in s["allOf"]:
                v = self.example(part, name, depth + 1)
                if not isinstance(v, dict):
                    return v
                merged |= v
            return merged
        for k in ("oneOf", "anyOf"):
            if s.get(k):
                real = [x for x in s[k] if self.deref(x).get("type") != "null"]
                return self.example(real[0], name, depth + 1, least) if real else None
        kind = s.get("type")
        if isinstance(kind, list):
            kind = next((x for x in kind if x != "null"), None)
        if kind == "object" or "properties" in s:
            need = set(s.get("required") or [])
            return {n: self.example(p, n, depth + 1, least) for n, p in (s.get("properties") or {}).items()
                    if n in need or (not least and self._plain(n, p))}
        if kind == "array":
            return [self.example(s.get("items") or {}, name, depth + 1, least)] if s.get("minItems") else []
        if kind in ("integer", "number"):
            lo = s.get("minimum", 1)
            if isinstance(s.get("exclusiveMinimum"), (int, float)) and not isinstance(s.get("exclusiveMinimum"), bool):
                lo = s["exclusiveMinimum"] + 1
            return min(max(lo, 1), s.get("maximum", float("inf")))
        if kind == "boolean":
            return False
        return self._string(s, name)

    def _plain(self, name: str, schema: Any) -> bool:
        """An optional field that an example can fill. One that may be null is written as a choice (anyOf) or a list of types."""
        s = self.deref(schema)
        if s.get("readOnly"):
            return False
        if s.get("type") in ("string", "integer", "number"):
            return True
        kinds = s["type"] if isinstance(s.get("type"), list) else [self.deref(x).get("type") for k in ("anyOf", "oneOf") for x in s.get(k) or []]
        # An optional id names a record that does not exist.
        return next((k for k in kinds if k != "null"), None) in ("string", "integer", "number") and not names_record(name)

    @staticmethod
    def _string(s: dict[str, Any], name: str) -> str:
        fixed = {"email": f"omniqa-{UNIQUE}@example.com", "date": "2027-03-15", "date-time": "2027-03-15T10:00:00Z",
                 "uuid": "00000000-0000-4000-8000-000000000001", "uri": "https://example.com/", "password": f"Omniqa-9!{UNIQUE}"}
        if s.get("format") in fixed:
            return fixed[s["format"]]
        if "email" in name.lower():
            return fixed["email"]
        if "password" in name.lower():
            return fixed["password"]
        return UNIQUE if s.get("maxLength", 99) < 24 else f"Omniqa {UNIQUE}"


class Op:
    def __init__(self, doc: Doc, method: str, path: str, item: dict[str, Any], raw: dict[str, Any]):
        self.doc, self.method, self.path = doc, method.upper(), path
        self.url = doc.prefix + path
        self.params = [p for p in map(doc.deref, [*(item.get("parameters") or []), *(raw.get("parameters") or [])]) if isinstance(p, dict)]
        security = raw.get("security", doc.raw.get("security")) or []
        self.secured = bool(security) and {} not in security
        self.as_someone = self.secured or not doc.states_security  # sent with a sign-in where there is one
        body = doc.deref(raw.get("requestBody") or {})
        self.body = ((body.get("content") or {}).get("application/json") or {}).get("schema")
        if self.body is None:  # Swagger 2.0
            self.body = next((p.get("schema") for p in self.params if p.get("in") == "body"), None)
        self.other_body = self.body is None and (bool(body.get("content")) or any(p.get("in") == "formData" for p in self.params))
        self.responses = raw.get("responses") or {}
        self.name = f"{self.method} {path}"

    def ok(self) -> tuple[list[int], dict[str, Any] | None]:
        codes = [int(c) for c in map(str, self.responses) if c.isdigit() and 200 <= int(c) < 300]
        schema = None
        if codes:
            r = self.doc.deref(self.responses.get(str(codes[0]), self.responses.get(codes[0]))) or {}
            schema = ((r.get("content") or {}).get("application/json") or {}).get("schema") or r.get("schema")
        return codes, schema

    @staticmethod
    def schema_of(p: dict[str, Any]) -> dict[str, Any]:
        return p.get("schema") or {k: v for k, v in p.items() if k not in ("name", "in", "required", "description")}

    def query(self) -> dict[str, str]:
        return {p["name"]: str(self.doc.example(self.schema_of(p), p["name"])) for p in self.params
                if p.get("in") == "query" and p.get("required")}

    @property
    def plain(self) -> bool:
        """Can be called without knowing the id of a record."""
        return "{" not in self.path and not any(p.get("in") == "header" and p.get("required") for p in self.params)


def openapi_scenarios(f: "Facts") -> Iterator[ScenarioSpec]:
    raw = f.bundle.openapi
    if not isinstance(raw, dict) or not isinstance(raw.get("paths"), dict):
        return
    doc = Doc(raw)
    ops = [Op(doc, m, path, item, item[m]) for path, item in raw["paths"].items() if isinstance(item, dict)
           for m in METHODS if isinstance(item.get(m), dict)]
    ordinary = [r for r in f.roles if r not in f.admins]
    for op in ops:
        role = next(iter(f.admins), None) if is_admin(op.path) else next(iter(ordinary or f.roles), None)
        if op.secured and role is None:
            continue
        yield from _operation(op, role if op.as_someone else None, ordinary)
    methods: dict[str, list[Op]] = {}
    for op in ops:
        methods.setdefault(op.path, []).append(op)
    for group in methods.values():
        secured = any(o.secured for o in group)
        role = (next(iter(f.admins), None) if is_admin(group[0].path) else next(iter(ordinary or f.roles), None)) if group[0].as_someone or secured else None
        if role or not secured:
            yield from _wrong_method(group[0], {o.method for o in group}, role)
    by_name = {o.name: o for o in ops}
    for op in ops:
        if op.method == "POST" and op.body and op.plain:
            yield from _lifecycle(op, by_name, f, ordinary)


def _operation(op: Op, role: str | None, ordinary: list[str]) -> Iterator[ScenarioSpec]:
    offer = of_endpoint(op.method, op.path)
    common: dict[str, Any] = {"adapter": "api", "feature_key": offer.key if offer else area(op.path)[0]}
    writes = op.method != "GET"
    url = re.sub(r"\{[^}]+\}", "999999999", op.url)  # an id that should not exist, so no real record is touched
    body = op.doc.example(op.body) if op.body else None
    send = {"query": op.query(), "json_body": body}
    key = f"api.{op.name}"

    if op.secured:
        yield spec(f"{key}.anonymous", f"{op.name} refuses a request without credentials", T.AUTHORIZATION,
                   [request(op.method, url, "Send it without credentials", no_5xx(), check(
                       "http_status", "The API description requires authentication", "specified", S.CRITICAL if writes else S.HIGH,
                       one_of=[401, 403] if op.plain else [401, 403, 404]), **send)],
                   priority=1, risk=S.HIGH, mutates_state=writes, **common)
        yield spec(f"{key}.bad_token", f"{op.name} refuses a malformed token", T.AUTHORIZATION,
                   [request(op.method, url, "Send a malformed token", no_5xx(), check(
                       "http_status", "The token is refused", "specified", S.HIGH, one_of=[401, 403] if op.plain else [401, 403, 404]),
                       headers={"Authorization": "Bearer not-a-real-token"}, **send)],
                   priority=2, risk=S.HIGH, mutates_state=writes, **common)
        if is_admin(op.path):
            for other in ordinary[:1]:
                yield spec(f"{key}.{slug(other)}", f"{op.name} refuses {other}", T.AUTHORIZATION,
                           [request(op.method, url, f"Send it as {other}", check("http_status", "Access is refused", severity=S.CRITICAL,
                                    one_of=[401, 403, 404]), auth_role=other, **send)],
                           priority=1, risk=S.CRITICAL, user_role=other, mutates_state=writes, **common)
    common |= {"user_role": role}

    if op.method == "GET" and op.plain:
        codes, schema = op.ok()
        checks = [no_5xx()]
        if codes:
            checks.append(check("http_status", "The documented status is returned", "specified", S.HIGH, one_of=codes))
        if schema:
            checks.append(check("json_schema", "The response matches the documented schema", "specified", S.MEDIUM, json_schema=op.doc.inline(schema)))
        yield spec(f"{key}.contract", f"{op.name} answers as documented", T.API,
                   [request("GET", op.url, "Send a valid request", *checks, query=op.query(), auth_role=role)], priority=1, risk=S.HIGH, **common)
        yield from _query_cases(op, role, key, common)
    if "{" in op.path and op.method == "GET":
        yield spec(f"{key}.unknown_id", f"{op.name} reports a record that does not exist", T.NEGATIVE,
                   [request("GET", url, "Ask for an unknown id", no_5xx(), check(
                       "http_status", "A 4xx status is returned", severity=S.MEDIUM, one_of=[400, 403, 404, 410, 422]), auth_role=role)], **common)
    if op.body and op.plain and op.method == "POST" and (answer := _answer(op)):
        yield spec(f"{key}.contract", f"{op.name} answers as documented", T.API,
                   [request("POST", op.url, "Send a valid request", no_5xx(), check(
                       "http_status", "The request is accepted", severity=S.MEDIUM, one_of=op.ok()[0]), json_body=body, auth_role=role), *answer],
                   priority=2, risk=S.HIGH, mutates_state=True, **common)
        small = op.doc.least(op.body)
        if small != body and isinstance(small, dict):
            left_out = sorted(set(body) - set(small))
            yield spec(f"{key}.required_only", f"{op.name} works without {', '.join(left_out)[:120]}", T.API,
                       [request("POST", op.url, "Send only the required fields", no_5xx(), check(
                           "http_status", "The other fields are optional, so the request is accepted", severity=S.MEDIUM,
                           one_of=op.ok()[0]), json_body=small, auth_role=role)],
                       priority=2, risk=S.HIGH, mutates_state=True, **common)
    if op.body and op.plain:
        yield from _body_cases(op, body, role, key, common)


def _query_cases(op: Op, role: str | None, key: str, common: dict[str, Any]) -> Iterator[ScenarioSpec]:
    steps = []
    for p in op.params:
        if p.get("in") != "query":
            continue
        name = p["name"]
        values = ["-1", "0", "999999999", "abc"] if _PAGING.match(name) else ["no_such_field", "'", "id;id", "-"] if _SORT.match(name) else ["'", "🚀"]
        for v in values:
            steps.append(request("GET", op.url, f"{name} = {v}", no_5xx(), query=op.query() | {name: v}, auth_role=role))
        for case, title, value in query_cases(name, op.doc.inline(op.schema_of(p)), bool(p.get("required"))):
            sent = {k: v for k, v in op.query().items() if k != name} | ({name: value} if value is not None else {})
            yield spec(f"{key}.query_{name}.{case}", f"{op.name} rejects a request {title}", T.NEGATIVE,
                       [request("GET", op.url, "Send the invalid query", no_5xx(), check(
                           "http_status", "The API description does not allow this query", "specified", S.LOW, one_of=[400, 404, 422]),
                           query=sent, auth_role=role)], priority=4, **common)
    if steps:
        yield spec(f"{key}.query_values", f"{op.name} handles unusual query values", T.BOUNDARY, steps[:20], priority=2, risk=S.HIGH, **common)


def _body_cases(op: Op, body: Any, role: str | None, key: str, common: dict[str, Any]) -> Iterator[ScenarioSpec]:
    if not isinstance(body, dict):
        return
    schema = op.doc.inline(op.body)
    props = {n: core(p)[0] for n, p in (core(schema)[0].get("properties") or {}).items()}
    shared = {**common, "mutates_state": True}
    for c in cases(schema, body):
        before: list[Step] = []
        if c.only_no_crash:
            result, title = [], f"{op.name} survives a body {c.title}"
        elif c.accepted:
            # A limit does not promise that the value fits the data: there may be less in stock. So the neighbour goes first, as
            # another record. If that is refused too, the limit is not the reason and nothing was tested.
            other = json.loads(json.dumps(c.inside).replace("{{unique}}", "{{unique}}2"))
            before = [request(op.method, op.url, "Send a value just inside the limit", check(
                "http_status", "A value just inside the limit is accepted", severity=c.severity, op="lt", number=400),
                json_body=other, auth_role=role).model_copy(update={"setup": True})]
            result = [check("http_status", "A value on the limit is accepted", severity=c.severity, op="lt", number=400)]
            title = f"{op.name} accepts a body {c.title}"
        else:
            result = [check("http_status", "The API description does not allow this body", "specified", c.severity, one_of=[400, 409, 413, 415, 422])]
            title = f"{op.name} rejects a body {c.title}"
        normal = not c.only_no_crash and not c.accepted
        yield spec(f"{key}.{c.key}", title, T.NEGATIVE if normal else T.BOUNDARY,
                   [*before, request(op.method, op.url, "Send the body", no_5xx(), *result, json_body=c.body, auth_role=role)],
                   priority=3 if normal else 4, **shared)
    yield spec(f"{key}.malformed", f"{op.name} rejects malformed JSON", T.NEGATIVE,
               [request(op.method, op.url, "Send broken JSON", no_5xx(), check("http_status", "A 4xx status is returned", severity=S.LOW, one_of=[400, 415, 422]),
                        raw_body='{"broken": ', headers={"Content-Type": "application/json"}, auth_role=role)], **shared)
    numeric = [n for n, p in props.items() if p.get("type") in ("integer", "number") and "minimum" not in p and "exclusiveMinimum" not in p
               and re.search(r"price|quantity|qty|amount|stock|cost", n, re.I)]
    for name in numeric:
        yield spec(f"{key}.negative_{name}", f"{op.name} rejects a negative {name}", T.BOUNDARY,
                   [request(op.method, op.url, f"Send {name} = -1", no_5xx(), check("http_status", "The value is rejected", severity=S.HIGH, one_of=[400, 409, 422]),
                            json_body=body | {name: -1}, auth_role=role)], priority=2, risk=S.HIGH, **shared)
    yield spec(f"{key}.concurrent", f"{op.name} handles simultaneous requests", T.RELIABILITY,
               [request(op.method, op.url, "Send five requests at once", no_5xx(), json_body=body, auth_role=role, repeat=5, concurrent=True)],
               priority=3, risk=S.HIGH, **shared)


def _wrong_method(first: Op, used: set[str], role: str | None) -> Iterator[ScenarioSpec]:
    """A method the document does not list. DELETE is never tried: it could work."""
    other = next((m for m in ("GET", "PUT", "PATCH") if m not in used), None)
    if other is None or not first.plain:
        return
    kw: dict[str, Any] = {} if other == "GET" else {"json_body": {}}
    yield spec(f"api.{other} {first.path}.wrong_method", f"{other} {first.path} is refused, as it is not documented", T.NEGATIVE,
               [request(other, first.url, f"Send {other}", no_5xx(), check(
                   "http_status", "The method is refused", severity=S.LOW, one_of=[400, 401, 403, 404, 405, 422, 501]), auth_role=role, **kw)],
               adapter="api", feature_key=area(first.path)[0], user_role=role, priority=4, mutates_state=other != "GET")


def _answer(op: Op) -> list[Step]:
    """Checked in a step of its own, which is reached only after the request succeeded."""
    _, schema = op.ok()
    return [Step(title="Read the answer", do=WaitFor(milliseconds=0), assertions=[check(
        "json_schema", "The response matches the documented schema", "specified", S.MEDIUM, json_schema=op.doc.inline(schema))])] if schema else []


def _id_field(schema: dict[str, Any]) -> str | None:
    props = schema.get("properties") or {}
    return "id" if "id" in props else next((n for n in props if n.endswith(("_id", "Id", "uuid"))), None)


def _lifecycle(create: Op, ops: dict[str, Op], f: "Facts", ordinary: list[str]) -> Iterator[ScenarioSpec]:
    """Create, read, change and delete one record that belongs to the scenario."""
    codes, schema = create.ok()
    body = create.doc.example(create.body)
    id_field = _id_field(create.doc.inline(schema)) if schema else None
    item = next((o.path for o in ops.values() if o.method == "GET" and re.fullmatch(re.escape(create.path.rstrip("/")) + r"/\{[^}]+\}", o.path)), None)
    if not id_field or not item or not isinstance(body, dict):
        return
    role = (next(iter(f.admins), None) if is_admin(create.path) else next(iter(ordinary or f.roles), None)) if create.as_someone else None
    if create.secured and role is None:
        return
    url = re.sub(r"\{[^}]+\}", "{{vars.id}}", create.doc.prefix + item)
    offer = of_endpoint("POST", create.path)
    common: dict[str, Any] = {"adapter": "api", "feature_key": offer.key if offer else area(create.path)[0], "user_role": role, "mutates_state": True, "priority": 1, "risk": S.HIGH}
    key, name = f"api.{create.path}", area(create.path)[1]
    def create_with(sent: Any) -> list[Step]:
        return [request("POST", create.url, "Create a record", no_5xx(S.CRITICAL), check(
                    "http_status", "The record is created", severity=S.HIGH, one_of=codes or [200, 201]), json_body=sent, auth_role=role),
                Step(title="Keep its id", do=Extract(var="id", source="json", expression=id_field))]

    full = create_with(body)
    # Here the record is only needed. Whether it can be created is the question of other scenarios.
    small = create.doc.least(create.body)
    made = [request("POST", create.url, "Create a record", check("http_status", "The record is created", severity=S.LOW, op="lt", number=400),
                    json_body=small, otherwise=body if body != small else None, auth_role=role).model_copy(update={"setup": True}), full[1]]
    delete = ops.get(f"DELETE {item}")
    clean = [request("DELETE", url, "Remove the record", auth_role=role)] if delete else []
    returned = set(create.doc.inline(ops[f"GET {item}"].ok()[1] or {}).get("properties") or {})
    same = [check("json_path", f"{k} has the saved value", severity=S.HIGH, expression=k, op="eq", value=v)
            for k, v in body.items() if k in returned and isinstance(v, (str, int, float)) and not isinstance(v, bool) and "password" not in k.lower()]
    found = check("http_status", "The record is returned", "specified", S.HIGH, one_of=[200])
    yield spec(f"{key}.create_read", f"{name} API: a new record can be read back unchanged", T.DATA_INTEGRITY,
               [*full, request("GET", url, "Read it", found, *same, auth_role=role)], cleanup=clean, **common)
    change = ops.get(f"PATCH {item}") or ops.get(f"PUT {item}")
    if change and change.body:
        new = change.doc.example(change.body)
        text = next((k for k, v in new.items() if isinstance(v, str) and k in returned and UNIQUE in v and "@" not in v), None) if isinstance(new, dict) else None
        if text:
            new[text] = f"{UNIQUE}x"
            yield spec(f"{key}.update", f"{name} API: a change is saved", T.DATA_INTEGRITY,
                       [*made, request(change.method, url, f"Change {text}", no_5xx(S.CRITICAL), json_body=new, auth_role=role),
                        request("GET", url, "Read it", check("json_path", f"{text} has the new value", severity=S.HIGH, expression=text, op="eq", value=new[text]),
                                auth_role=role)], cleanup=clean, **common)
    if delete:
        yield spec(f"{key}.delete", f"{name} API: a deleted record is gone", T.DATA_INTEGRITY,
                   [*made, request("DELETE", url, "Delete it", no_5xx(S.CRITICAL), check("http_status", "The delete succeeds", "specified", S.HIGH, op="lt", number=300), auth_role=role),
                    request("GET", url, "Read it again", check("http_status", "The record is gone", severity=S.HIGH, one_of=[404, 410]), auth_role=role)], **common)
    others = [r for r in ordinary if r != role]
    if create.secured and others and re.search(r"order|profile|account|invoice|message|payment|address|document|ticket|note", create.path, re.I):
        yield spec(f"{key}.other_user", f"{name} API: another user cannot read the record", T.AUTHORIZATION,
                   [*made, request("GET", url, f"Read it as {others[0]}", check("http_status", "Access is refused", severity=S.CRITICAL, one_of=[401, 403, 404]),
                                   auth_role=others[0])], cleanup=clean, **{**common, "risk": S.CRITICAL})
    unique = [k for k in body if re.search(r"email|username|sku|slug", k, re.I)]
    if unique:
        yield spec(f"{key}.duplicate", f"{name} API: a duplicate {unique[0]} is rejected", T.DATA_INTEGRITY,
                   [*full, request("POST", create.url, "Create the same record again", no_5xx(), check(
                       "http_status", "The duplicate is rejected", severity=S.HIGH, one_of=[400, 409, 422]), json_body=body, auth_role=role)], cleanup=clean, **common)
