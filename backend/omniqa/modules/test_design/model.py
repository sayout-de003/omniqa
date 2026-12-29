"""What the API description says about the records of an application: how each is created, read, changed and removed, which
other records it needs, and which operations move it on. Pure: no database, no model."""

import re
from dataclasses import dataclass, field
from typing import Any

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.naming import entity_name, field_name, resource, singular, words
from omniqa_contracts.outside import removes_data
from omniqa_contracts.quality import RuleDefinition
from omniqa_contracts.scenario import Extract, ScenarioSpec, Step, http_requests
from pydantic import TypeAdapter

from ..knowledge_graph.capabilities import of_endpoint
from ..knowledge_graph.paths import area, is_admin, normalize
from ..scenarios.build import UNIQUE, check, request, spec
from ..scenarios.generators import Facts
from ..scenarios.openapi import METHODS, Doc, Op
from ..scenarios.violations import core

RULE = TypeAdapter(RuleDefinition)
STOCK = re.compile(r"(^|_)(stock|inventory|available|on_hand|capacity|seats|remaining|balance|credits?|spots|slots|quota)(_|$)")
QUANTITY = re.compile(r"(^|_)(quantity|qty|count|units|seats|guests|tickets)$")
MONEY = re.compile(r"(^|_)(price|amount|cost|fee|rate|total|subtotal)(_|$)")
VOLATILE = re.compile(r"(^|_)(id|at|time|date|timestamp|version|revision|updated|modified|etag|code|phone|zip|year)$")
STATE = re.compile(r"(^|_)(status|state|stage|phase)$")
# Roles that may well see the records of other people. A refusal cannot be expected for them.
PRIVILEGED = re.compile(r"admin|owner|super|manager|staff|support|agent|audit|moderat|operator|editor|lead|teacher|doctor", re.I)


@dataclass
class Known:
    """A business rule in the form that the designers use."""

    key: str
    definition: Any
    binding: bool
    statement: str = ""

    @property
    def oracle(self) -> str:
        return "specified" if self.binding else "heuristic"


def op_key(method: str, path: str) -> str:
    return f"{method.upper()} {normalize(path)}"


def split_operation(text: str) -> tuple[str, str] | None:
    method, _, path = text.strip().partition(" ")
    return (method.upper(), path.strip()) if method.upper() in {m.upper() for m in METHODS} and path.strip().startswith("/") else None


@dataclass
class Resource:
    entity: str
    path: str
    create: Op
    body: dict[str, Any]  # inlined schema of the body that creates it
    id_path: str
    read: Op | None = None
    change: Op | None = None
    delete: Op | None = None
    listing: Op | None = None
    actions: list[Op] = field(default_factory=list)
    shown: dict[str, Any] | None = None  # fields of the answer to a read; None = not documented
    prefix: str = ""  # path to those fields

    def field_of(self, name: str) -> str | None:
        """The key of a field in the answer. An undocumented answer may well have it."""
        if self.shown is None:
            return name
        return next((k for k in self.shown if field_name(k) == field_name(name)), None)

    def in_body(self, op: Op | None, name: str) -> str | None:
        props = fields_of(op) if op else {}
        return next((k for k in props if field_name(k) == field_name(name)), None)

    def numbers(self) -> list[str]:
        """Amounts and counts, without ids, dates and versions."""
        return [k for k, p in (self.shown or {}).items() if core(p)[0].get("type") in ("integer", "number") and not VOLATILE.search(field_name(k))]

    @property
    def state(self) -> str | None:
        return next((k for k, p in (self.shown or {}).items() if STATE.search(field_name(k)) and core(p)[0].get("type") in (None, "string")), None)


def fields_of(op: Op) -> dict[str, Any]:
    return core(op.doc.inline(op.body))[0].get("properties") or {} if op.body else {}


def past(verb: str) -> set[str]:
    """pay -> paid, ship -> shipped, archive -> archived"""
    fixed = {"pay": "paid", "send": "sent", "hold": "held", "begin": "begun", "sell": "sold", "refund": "refunded"}
    return {verb, verb + "ed", verb + "d", verb + verb[-1:] + "ed", verb[:-1] + "ied" if verb.endswith("y") else verb, fixed.get(verb, verb)}


def last_word(path: str) -> str:
    return next((p for p in reversed(path.split("/")) if p and not p.startswith("{")), "")


class Api:
    def __init__(self, facts: Facts, guards: dict[str, list[str]] | None = None, may_delete: bool = True):
        """`guards`: operation -> the only roles that may use it, from permission rules. `may_delete`: whether the environment
        lets a test delete. If not, a scenario that cleans up would never run, so the records stay."""
        self.facts = facts
        self.ordinary = [r for r in facts.roles if r not in facts.admins and not PRIVILEGED.search(r)]
        self.guards = guards or {}
        self.may_delete = may_delete
        self.source_guards = {op_key(s.method, s.path): " ".join(s.auth) for s in facts.source_routes if s.auth}
        self.ops: dict[str, Op] = {}
        self.resources: dict[str, Resource] = {}
        raw = facts.bundle.openapi
        if not isinstance(raw, dict) or not isinstance(raw.get("paths"), dict):
            return
        doc = Doc(raw)
        for path, item in raw["paths"].items():
            for m in METHODS if isinstance(item, dict) else ():
                if isinstance(item.get(m), dict):
                    op = Op(doc, m, path, item, item[m])
                    self.ops[op_key(m, path)] = op
        for op in self.ops.values():
            if op.method == "POST" and op.body and not op.path.rstrip("/").endswith("}") and not area(op.path)[0].startswith("auth."):
                self._resource(op)

    def _resource(self, create: Op) -> None:
        base = create.path.rstrip("/")
        items = [o for o in self.ops.values() if re.fullmatch(re.escape(base) + r"/\{[^}]+\}", o.path.rstrip("/"))]
        read = next((o for o in items if o.method == "GET"), None)
        if not items:
            return
        shown, prefix = _record(read or create)
        made, made_prefix = _record(create)
        id_name = _id_name(made)
        if made is not None and id_name is None:
            return
        entity = resource(base)
        if not entity or entity in self.resources:
            return
        item = items[0].path.rstrip("/")
        def one(*methods: str) -> Op | None:
            return next((o for m in methods for o in items if o.method == m), None)

        self.resources[entity] = Resource(
            entity, base, create, core(create.doc.inline(create.body))[0], made_prefix + (id_name or "id"), read, one("PATCH", "PUT"), one("DELETE"),
            self.ops.get(op_key("GET", base)), [o for o in self.ops.values() if o.method in ("POST", "PUT", "PATCH")
                                                and re.fullmatch(re.escape(item) + r"/[^/{}]+", o.path.rstrip("/")) and not self._nested(o)], shown, prefix)

    def _nested(self, op: Op) -> bool:
        """/orders/{id}/items creates another record. /orders/{id}/cancel moves the order on."""
        return singular(last_word(op.path).lower()) != last_word(op.path).lower() and any(
            k.startswith("GET ") and k == op_key("GET", op.path) for k in self.ops)

    def find(self, entity: str) -> Resource | None:
        return self.resources.get(entity_name(entity))

    def operation(self, text: str) -> Op | None:
        """An operation that a rule names. The source may leave out the prefix a router is mounted under."""
        parts = split_operation(text)
        if parts is None:
            return None
        key = op_key(*parts)
        tail = key.partition(" ")[2]
        return self.ops.get(key) or next((o for k, o in self.ops.items() if o.method == parts[0] and (
            k.endswith(tail) or op_key(o.method, o.url) == key) and tail != "/"), None)

    def role(self, op: Op) -> str | None:
        """The least privileged account that may use the operation, as far as anything says who may."""
        key = op_key(op.method, op.path)
        if key in self.guards:
            return next((r for r in self.facts.roles if r.casefold() in {x.casefold() for x in self.guards[key]}), None)
        if not op.as_someone:
            return None
        admin = is_admin(op.path) or re.search(r"admin|staff|perm|role", self.source_guards.get(key, ""), re.I)
        ordinary = [r for r in self.facts.roles if r not in self.facts.admins]
        return next(iter(self.facts.admins), None) if admin else next(iter([*self.ordinary, *ordinary, *self.facts.roles]), None)

    def references(self, schema: Any) -> dict[str, "Resource"]:
        """Fields of a body that hold the id of another record: customer_id, productId."""
        out = {}
        for name in core(schema)[0].get("properties") or {}:
            parts = words(name)
            if len(parts) > 1 and parts[-1] in ("id", "uuid") and (found := self.resources.get(entity_name("_".join(parts[:-1])))):
                out[name] = found
        return out


def _record(op: Op) -> tuple[dict[str, Any] | None, str]:
    """(fields of the record in the answer, path to them). {"data": {...}} is looked through."""
    _, schema = op.ok()
    if not schema:
        return None, ""
    props = core(op.doc.inline(schema))[0].get("properties")
    if not props:
        return None, ""
    if _id_name(props) is None:
        for name, p in props.items():
            inner = core(p)[0].get("properties")
            if inner and _id_name(inner):
                return inner, f"{name}."
    return props, ""


def _id_name(props: dict[str, Any] | None) -> str | None:
    if not props:
        return None
    return "id" if "id" in props else next((n for n in props if words(n)[-1:] in (["id"], ["uuid"])), None)


# ---------------------------------------------------------------- building steps
@dataclass
class Made:
    resource: Resource
    var: str
    body: dict[str, Any]
    role: str | None
    parents: list["Made"]  # every record it refers to
    outer: "Made | None" = None  # the one whose address its own address continues

    @property
    def id(self) -> str:
        return f"{{{{vars.{self.var}}}}}"

    def url(self, op: Op) -> str:
        params = re.findall(r"\{[^}]+\}", op.path)
        values = [*([self.outer.id] if self.outer and len(params) > 1 else []), self.id]
        path = op.url
        for p, v in zip(params, values, strict=False):
            path = path.replace(p, v, 1)
        return path


class NotPossible(Exception):
    """The description does not say enough to build this scenario."""


class Maker:
    """Collects the steps of one scenario. It touches only records that it creates, and removes them at the end."""

    def __init__(self, api: Api):
        self.api = api
        self.steps: list[Step] = []
        self.cleanup: list[Step] = []
        self.count = 0
        self.role: str | None = None

    # ---- bodies
    def body(self, op: Op, parents: list[Made], values: dict[str, Any] | None = None) -> Any:
        """A valid example. Ids point at records of this scenario; `values` wins, by the name of the field at any depth."""
        if not op.body:
            return None
        self.count += 1
        tag = "" if self.count == 1 else f"-{self.count}"
        wanted = {field_name(k): v for k, v in (values or {}).items()}
        return self._fill(op.doc.inline(op.body), self._example(op), op, parents, wanted, tag)

    @staticmethod
    def _example(op: Op) -> Any:
        """The required fields, and an optional name by which people recognise the record."""
        small, full = op.doc.least(op.body), op.doc.example(op.body)
        if op.method != "POST" or not isinstance(small, dict) or not isinstance(full, dict):
            return full
        return {k: v for k, v in full.items() if k in small or re.search(r"(^|_)(name|title|subject|label)$", field_name(k))}

    def _fuller(self, op: Op, body: dict[str, Any], values: dict[str, Any] | None) -> dict[str, Any] | None:
        """The same record with its other plain fields. An application may crash without one that it calls optional."""
        full, given = op.doc.example(op.body), {field_name(k) for k in values or {}}
        refs = self.api.references(op.doc.inline(op.body))
        more = {k: v.replace(UNIQUE, f"{UNIQUE}-{self.count}") if isinstance(v, str) else v for k, v in full.items() if k not in body and k not in refs and field_name(k) not in given} if isinstance(full, dict) else {}
        return {**more, **body} if more else None

    def _fill(self, schema: Any, value: Any, op: Op, parents: list[Made], values: dict[str, Any], tag: str) -> Any:
        s = core(schema)[0]
        if s.get("type") == "array" or isinstance(value, list):
            items = s.get("items") or {}
            entries = value or ([op.doc.example(items)] if core(items)[0].get("properties") else [])
            return [self._fill(items, x, op, parents, values, tag) for x in entries]
        if not isinstance(value, dict):
            return value.replace(UNIQUE, UNIQUE + tag) if isinstance(value, str) else value
        refs = self.api.references(s)
        out = {}
        for name, p in (s.get("properties") or {}).items():
            if field_name(name) in values:
                if values[field_name(name)] is not ...:
                    out[name] = values[field_name(name)]
                continue
            if op.method != "POST" and values and name not in (s.get("required") or []):
                continue  # a change sends what it changes, not an example of every other field
            if name in refs and (name in (s.get("required") or []) or name in value):
                out[name] = self._parent(refs[name], parents).id
            elif name in value:
                out[name] = self._fill(p, value[name], op, parents, values, tag)
            elif core(p)[0].get("type") == "array" and self.api.references(core(p)[0].get("items") or {}):
                out[name] = self._fill(p, [], op, parents, values, tag)
        return out

    def _parent(self, r: Resource, parents: list[Made]) -> Made:
        found = next((p for p in parents if p.resource is r), None)
        if found is None:
            found = self.create(r, STOCKED)
            parents.append(found)
        return found

    # ---- steps
    def add(self, *steps: Step) -> None:
        self.steps += steps
        if len(self.steps) > 60:
            raise NotPossible("too many steps")

    def ready(self, step: Step) -> None:
        """A step that only prepares. When it does not work, nothing was tested."""
        self.add(step.model_copy(update={"setup": True, "assertions": [
            *step.assertions, check("http_status", "The step works", severity=S.LOW, op="lt", number=400)]}))

    def create(self, r: Resource, values: dict[str, Any] | None = None, parents: list[Made] | None = None, role: str | None = ...) -> Made:
        if self.count > 12:
            raise NotPossible("the records need each other in a circle")
        role = self.api.role(r.create) if role is ... else role
        if role is None and r.create.secured:
            raise NotPossible("no test account may create it")
        self.role = self.role or role
        own = list(parents or [])
        body = self.body(r.create, own, _for(r, values))
        if not isinstance(body, dict):
            raise NotPossible("the body is not an object")
        made = Made(r, f"{r.entity}_{self.count}", body, role, own)
        params = re.findall(r"\{[^}]+\}", r.create.path)
        if params:  # /orders/{id}/items: the outer record comes first
            outer = self.api.find(resource(r.path.rsplit("/", 1)[0]))
            if outer is None or len(params) > 1:
                raise NotPossible("the outer record cannot be created")
            holder = self._parent(outer, own)
            made.outer = holder
            url = re.sub(r"\{[^}]+\}", holder.id, r.create.url)
        else:
            url = r.create.url
        self.ready(request("POST", url, f"Create a {r.entity.replace('_', ' ')}", json_body=body, auth_role=role,
                           otherwise=self._fuller(r.create, body, values)))
        self.add(self.note(made.var, r.id_path, "Keep its id"))
        if r.delete and self.api.may_delete:
            self.cleanup.insert(0, request("DELETE", made.url(r.delete), f"Remove the {r.entity.replace('_', ' ')}", auth_role=self.api.role(r.delete) or role))
            self.cleanup[0].optional = True
        return made

    @staticmethod
    def note(var: str, path: str, title: str = "") -> Step:
        return Step(title=title or f"Note {path}", do=Extract(var=var, source="json", expression=path))

    def read(self, m: Made, title: str, *checks: Any, setup: bool = False) -> None:
        if m.resource.read is None:
            raise NotPossible("the record cannot be read")
        step = request("GET", m.url(m.resource.read), title, *checks, auth_role=m.role)
        self.ready(step) if setup else self.add(step)

    def watch(self, records: list[Made], suffix: str) -> dict[str, str]:
        """Reads the numbers of these records into variables: name -> variable."""
        out = {}
        for m in records:
            names = m.resource.numbers()
            # What was sent as a constant and never moves says little; a stock or a total comes first.
            names.sort(key=lambda n: (not STOCK.search(field_name(n)), not MONEY.search(field_name(n))))
            if not names or m.resource.read is None:
                continue
            self.read(m, f"Read the {m.resource.entity.replace('_', ' ')}", setup=True)
            for n in names[:3]:
                var = f"{m.var}_{field_name(n)}"
                out[f"{m.resource.entity}.{n}"] = f"{var}_{suffix}"
                self.add(self.note(f"{var}_{suffix}", m.resource.prefix + n))
        return out

    def act(self, m: Made, op: Op, title: str, *checks: Any, values: dict[str, Any] | None = None, setup: bool = False, role: str | None = ...) -> None:
        self.ready(self.action(m, op, title, *checks, values=values, role=role)) if setup else self.add(
            self.action(m, op, title, *checks, values=values, role=role))

    def action(self, m: Made, op: Op, title: str, *checks: Any, values: dict[str, Any] | None = None, role: str | None = ...) -> Step:
        return request(op.method, m.url(op), title, *checks, json_body=self.body(op, [*m.parents, m], values),
                       auth_role=(self.api.role(op) or m.role) if role is ... else role)

    def build(self, key: str, title: str, category: Any, op: Op, technique: str, hypothesis: str, rule: Known | None = None, **kw: Any) -> ScenarioSpec:
        offer = of_endpoint(op.method, op.path)
        kw.setdefault("priority", 1 if rule and rule.binding else 2)
        kw.setdefault("risk", S.HIGH)
        deletes = any(removes_data(r.method, r.url) for s in self.steps for r in http_requests(s.do))
        return spec(f"design.{key}"[:290], title[:290], category, self.steps, adapter="api", cleanup=self.cleanup[:10],
                    feature_key=offer.key if offer else area(op.path)[0], user_role=self.role, mutates_state=True, destructive=deletes,
                    technique=technique, hypothesis=hypothesis, rule_keys=[rule.key] if rule else [], objective=rule.statement if rule else hypothesis, **kw)


STOCKED = {"*stock": 10}


def _for(r: Resource, values: dict[str, Any] | None) -> dict[str, Any]:
    """`*stock` stands for the field that counts what is left, whatever its name is."""
    out = dict(values or {})
    if "*stock" in out:
        amount = out.pop("*stock")
        name = stock_field(r)
        if name:
            limit = core((r.body.get("properties") or {}).get(name))[0]
            if limit.get("maximum", amount) >= amount >= limit.get("minimum", amount):
                out[name] = amount
    return out


def stock_field(r: Resource) -> str | None:
    """A field that is set when the record is created, shown when it is read, and counts what is left."""
    return next((n for n, p in (r.body.get("properties") or {}).items() if core(p)[0].get("type") in ("integer", "number")
                 and STOCK.search(field_name(n)) and r.field_of(n)), None)
