"""Business rules read in the code: limits, states and their changes, uniqueness, required input, ownership, roles, totals.

Nothing is executed. A rule is reported only when the code states it without a condition: a guard that is one of the first things a
function does, a declared constraint, a table of transitions. When a pattern can mean two things, nothing is reported.
"""

import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

from omniqa_contracts.discovery import ModelInfo, RouteInfo
from omniqa_contracts.enums import Confidence
from omniqa_contracts.naming import entity_name, field_name, resource, words
from omniqa_contracts.quality import SourceRule, StateChange, TransitionRule

from .index import Repo, Resolver, SourceFile
from .js_code import JsCode
from .python_code import PythonCode
from .rules_base import GENERIC, Bounds, is_status
from .rules_declared import Declared
from .rules_ir import (
    Assign,
    Attr,
    Bin,
    Call,
    Cmp,
    Const,
    Do,
    Exit,
    Expr,
    Function,
    If,
    Logic,
    Map,
    Name,
    Nested,
    Not,
    Seq,
    dotted,
    expressions,
    number,
    statements,
    text,
    walk,
)

log = logging.getLogger(__name__)
_BODY = re.compile(r"^(self\.|this\.)?(((request|req|ctx\.request|c\.req|event)\.(form|json|data|POST|get_json|values|body|formData|parseBody))|"
                   r"\w*form\.cleaned_data|cleaned_data|\w*serializer\.validated_data|validated_data)$")
_BODY_NAMES = {"body", "payload", "dto"}
_FRAMEWORK = {"self", "this", "cls", "req", "request", "res", "response", "next", "db", "session", "ctx", "context", "app", "conn", "tx", "args",
              "kwargs", "event", "logger", "reply"}
_CONVERT = {"int", "float", "str", "Decimal", "Number", "parseInt", "parseFloat", "String"}
_LOADERS = {"get", "first", "one", "one_or_none", "scalar", "scalar_one", "scalar_one_or_none", "get_object_or_404", "get_or_404", "first_or_404",
            "get_one", "fetchone", "findById", "findOne", "findUnique", "findUniqueOrThrow", "findFirst", "findFirstOrThrow", "findByPk", "findOneBy",
            "findOneOrFail", "findOneByOrFail", "findByIdOrFail", "scalars", "exists"}
_USER = r"(?i)(^|\.)(current_?user|user|principal|identity|me|session|auth|actor|viewer|claims|g)(\.\w+)*\."
_USER_ID = re.compile(_USER + r"(id|_id|user_?id|sub|uid|pk)$|^current_?user_?id$|^(request|req|self\.request|g)\.user$|^current_?user$")
_ROLE = re.compile(_USER + r"role(_?name)?$")
_IS_ADMIN = re.compile(r"(?i)(^|\.)is_?(admin|superuser)$")
# Not organizations or accounts: two test users of one organization would be "other owners" by mistake.
_OWNER = re.compile(r"^(owner|user|author|customer|creator|created_by|member|buyer|seller|patient|student)(_id)?$")
_ACCESS = re.compile(r"(?i)forbidden|permission|unauthori[sz]ed|access_?denied|not_?found|404|403")
_EXISTS = re.compile(r"(?i)\balready (exists?|registered|taken|in use|used|booked)\b|\b(is|name|email|username) taken\b|duplicate|must be unique")
_INPUT_CLASS = re.compile(r"(Dto|DTO|Input|Request|Payload|Body|Params|Create|Update|In|Data|Form|Command)$")
_SIGNED_IN = re.compile(r"(?i)current|token|auth|identity|claims")
_FAULTS = {"RuntimeError", "AssertionError", "NotImplementedError", "SystemExit", "KeyboardInterrupt", "StopIteration", "ImportError", "TimeoutError",
           "ConnectionError", "OSError", "IOError", "EnvironmentError", "ImproperlyConfigured", "ConfigurationError", "InternalServerError"}
_TABLE_NAME = re.compile(r"(?i)transition|next_?(status|state)|status_?(flow|changes|moves|graph)|state_?(machine|flow)|"
                         r"allowed_?(next_?)?(status(es)?|states?|changes|moves)$")
_TOTAL = re.compile(r"(^|_)(total|subtotal|amount|balance|net|gross|due|remaining|outstanding)($|_(amount|price|due|cost))")
_ADMIN_WORDS = {"require", "requires", "required", "is", "ensure", "verify", "check", "only", "admin", "user", "get", "current", "auth", "guard",
                "must", "be", "administrator", "permission", "allow", "middleware", "admins", "has", "role"}
_ROLE_GUARD = re.compile(r"(?i)^(require|requires|check|has|with|allow|allowed|ensure|verify|authorize|restrict_?to)?_?(any_?)?roles?(_?(required|allowed|"
                         r"accepted|checker|guard|only))?$|^restrict_?to$|^(roles_?allowed|has_?any_?role)$")
_UPDATE = re.compile(r"(?i)^\s*update\s+[\"`]?(\w+)[\"`]?\s+set\s+([\s\S]+?)(?:\s+where\s+([\s\S]+))?$")


@dataclass(frozen=True)
class Read:
    """One field that an expression reads."""

    entity: str
    name: str
    var: str = ""  # variable that holds the record; "" for input that belongs to no record yet
    input: bool = False  # given by the caller, not stored
    body: bool = False  # part of the request body
    defaulted: bool = False
    integer: bool = False


@dataclass
class Rejection:
    code: int | None
    name: str
    text: str

    @property
    def access(self) -> bool:
        return self.code in (401, 403, 404) or (self.code is None and bool(_ACCESS.search(self.name)))

    @property
    def validation(self) -> bool:
        return self.code in (None, 400, 409, 412, 422) and not self.access


@dataclass
class Table:
    name: str
    file: SourceFile
    line: int
    moves: list[tuple[str, str]]
    states: list[str]
    enum: str = ""
    entity: str = ""
    field: str = ""
    enforced: bool = False


@dataclass
class Move:
    source: str
    to: str
    via: str
    file: SourceFile
    line: int
    symbol: str


@dataclass
class Scope:
    fn: Function
    entity: str = ""
    routes: list[RouteInfo] = field(default_factory=list)
    vars: dict[str, tuple[str, str]] = field(default_factory=dict)  # name -> (body | record | self, entity)
    loaded: set[str] = field(default_factory=set)
    fields: dict[str, Read] = field(default_factory=dict)
    values: dict[str, Expr] = field(default_factory=dict)
    lookups: dict[str, tuple[str, list[str], int]] = field(default_factory=dict)
    guards: dict[tuple[str, str], tuple[str, set[str]]] = field(default_factory=dict)  # (var, field) -> (entity, states)


class Rules(Declared):
    def extract(self) -> list[SourceRule]:
        self.moves: dict[tuple[str, str], list[Move]] = {}
        self.sums: dict[tuple[str, str], dict[str, tuple[SourceFile, int, str]]] = {}
        self.owned: dict[tuple[str, str], tuple[list[str], bool, SourceFile, int, str]] = {}
        self.inline_roles: dict[tuple[str, str], tuple[set[str], SourceFile]] = {}
        self.tables_found = list(self._transition_tables())
        self._link_routes()
        self.declared()
        self.route_parameters()
        self._checkers()
        for fn in self.functions:
            try:
                self._function(fn)
            except RecursionError:
                self.repo.note(f"{fn.file.path}: a function is nested too deeply, so no rules were read in it.")
        for (entity, owner), (routes, privileged, f, line, symbol) in sorted(self.owned.items(), key=lambda x: x[0]):
            self.ownership(entity, owner, routes, f, line, privileged=privileged, symbol=symbol)
        for (entity, name), found in sorted(self.sums.items()):
            if len(found) == 1:  # two different calculations of one total: which one is right is not known
                right, (f, line, symbol) = next(iter(found.items()))
                self.formula(entity, name, right, f, line, symbol=symbol)
        self._emit_transitions()
        self._permissions()
        return [self.found[k] for k in sorted(self.found)]

    # ------------------------------------------------------------ which route reaches a function
    def _link_routes(self) -> None:
        self.reached: dict[int, list[RouteInfo]] = {}
        by_symbol = {fn.symbol: fn for fn in self.functions if fn.symbol}
        by_name: dict[str, list[Function]] = {}
        for fn in self.functions:
            by_name.setdefault(fn.name, []).append(fn)
        direct: list[tuple[RouteInfo, Function]] = []
        for r in self.routes:
            fn = by_symbol.get(r.handler or "")
            if fn is None and r.handler is None:
                inline = [x for x in self.functions if x.file.path == r.ref.path and x.enclosing == r.ref.line_start and not x.name]
                fn = max(inline, key=lambda x: x.end - x.line) if inline else None
            if fn is not None:
                direct.append((r, fn))
                self.reached.setdefault(id(fn), []).append(r)
        handlers = {id(fn) for _, fn in direct}
        for r, fn in direct:
            called = {dotted(e.func).split(".")[-1] for e in expressions(fn.body) if isinstance(e, Call)}
            for name in called:
                hits = by_name.get(name, [])
                if len(hits) == 1 and id(hits[0]) not in handlers and r not in self.reached.get(id(hits[0]), []):
                    self.reached.setdefault(id(hits[0]), []).append(r)

    def _via(self, sc: Scope) -> str:
        routes = {f"{r.method} {r.path}" for r in sc.routes if r.method}
        return next(iter(routes)) if len(routes) == 1 else sc.fn.name

    # ------------------------------------------------------------ one function
    def _scope(self, fn: Function) -> Scope:
        sc = Scope(fn, routes=self.reached.get(id(fn), []))
        about = {resource(r.path) for r in sc.routes}
        noun = entity_name(fn.name)
        verbless = "_".join(words(fn.name)[1:])
        sc.entity = next(iter(about)) if len(about) == 1 else next(
            (e for e in (entity_name(verbless) if verbless else "", noun) if e in self.entities), "")
        owner = entity_name(fn.owner) if fn.owner else ""
        if owner in self.entities and (fn.owner in self.persisted or fn.owner in self.classes or owner in self.persisted.values()):
            sc.vars["self"] = sc.vars["this"] = ("self", owner)
        path_names = {p for r in sc.routes for p in re.findall(r"\{(\w+)\}", r.path)}
        for name, hint in fn.params.items():
            if name in _FRAMEWORK or name in path_names:
                continue
            kinds = [w for w in re.findall(r"\w+", hint) if w in self.persisted or w in self.classes or entity_name(w) in self.entities]
            if "@Body" in hint:
                sc.vars[name] = ("body", entity_name(kinds[0]) if kinds else sc.entity)
            elif kinds and "Depends" not in hint:
                stored = kinds[0] not in self.inputs and (kinds[0] in self.persisted or not _INPUT_CLASS.search(kinds[0]))
                sc.vars[name] = ("record" if stored else "body", entity_name(kinds[0]))
            elif name in _BODY_NAMES and not re.match(r"(int|float|str|bool|number|string)\b", hint):
                sc.vars[name] = ("body", sc.entity)
            elif entity_name(name) in self.entities and entity_name(name) == name.lower() and not re.match(r"(int|float|str|bool|number|string)\b", hint):
                sc.vars[name] = ("record", name.lower())
            elif sc.entity and "Depends" not in hint and re.fullmatch(r"|(Optional\[)?(int|float|str|Decimal|number|string)\]?(\s*\|\s*None)?", hint):
                sc.fields[name] = Read(sc.entity, name, input=True, integer="int" in hint)
        self._validator(sc)
        return sc

    def _validator(self, sc: Scope) -> None:
        """@field_validator("quantity") def check(cls, value): the parameter is the field."""
        for m in sc.fn.marks:
            if isinstance(m, Call) and dotted(m.func).split(".")[-1] in ("field_validator", "validator", "validates") and len(m.args) == 1 and text(m.args[0]):
                names = [p for p in sc.fn.params if p not in ("self", "cls", "key", "info", "values")]
                if names and sc.fn.owner:
                    sc.fields[names[0]] = Read(entity_name(sc.fn.owner), text(m.args[0]), input=True)

    def _function(self, fn: Function) -> None:
        sc = self._scope(fn)
        bounds: dict[tuple[str, str, str], Bounds] = {}
        for s in fn.body:
            if isinstance(s, Assign):
                self._move(sc, s.target, s.value, s.line)
                self._writes(sc, s.value, s.line)
                self._sum(sc, s)
                self._bind(sc, s)
            elif isinstance(s, Do):
                self._writes(sc, s.value, s.line)
            elif isinstance(s, If):
                rejected = rejection(s.body)
                if rejected and (rejected.validation or rejected.access):
                    self._guard(sc, s, rejected, bounds)
                else:
                    self._branch(sc, s)
                    self._forget(sc, [*s.body, *s.orelse])
            elif isinstance(s, Nested):
                self._forget(sc, s.body)
            elif isinstance(s, Exit):
                if s.value is not None:
                    self._writes(sc, s.value, s.line)
                    if any(dotted(m).split(".")[-1] in ("property", "cached_property", "hybrid_property") for m in fn.marks) and len(fn.body) <= 2:
                        self._sum(sc, Assign(Attr(Name("self"), fn.name), s.value, s.line))
                break
        for b in bounds.values():
            self.limit(b)
        for e in expressions(fn.body):
            if isinstance(e, Call):
                self._constructed_sum(sc, e, fn)
                self._ownership_filter(sc, e)
                for a in e.args:
                    self._sql_move(sc, a, fn.line)

    def _forget(self, sc: Scope, body: list) -> None:
        for s in statements(body):
            if isinstance(s, Assign):
                base, _, last = dotted(s.target).rpartition(".")
                self._drop(sc, f"{base}.{field_name(last)}" if base else last)

    @staticmethod
    def _drop(sc: Scope, name: str) -> None:
        for d in (sc.vars, sc.fields, sc.values, sc.lookups):
            d.pop(name, None)
        sc.loaded.discard(name)
        for key in [k for k in sc.guards if k[0] == name or f"{k[0]}.{k[1]}" == name]:
            del sc.guards[key]

    def _bind(self, sc: Scope, s: Assign) -> None:
        if not isinstance(s.target, Name):
            return
        name, value = s.target.id, s.value
        body, read, record = self._container(value, sc), self._read(value, sc), self._loaded(value, name)
        lookup = self._lookup(value, sc)
        self._drop(sc, name)
        sc.values[name] = value
        if body is not None:
            sc.vars[name] = ("body", body)
        elif read is not None and read.input:
            sc.fields[name] = read
        elif record:
            sc.vars[name] = ("record", record)
            # user = db.get(User, session["user_id"]) is the visitor; user = db.get(User, user_id) is somebody.
            if not any(_SIGNED_IN.search(dotted(x).split(".")[-1]) or _USER_ID.search(dotted(x)) for x in walk(value) if isinstance(x, Name | Attr)):
                sc.loaded.add(name)
        if lookup:
            sc.lookups[name] = (*lookup, s.line)

    def _container(self, e: Expr, sc: Scope) -> str | None:
        """The entity of a request body, "" when it is not known, None when this is no request body."""
        while isinstance(e, Logic) and e.op == "or" and isinstance(e.items[-1], Map | Const):  # request.get_json() or {}
            e = e.items[0]
        if isinstance(e, Name):
            kind = sc.vars.get(e.id)
            return kind[1] if kind and kind[0] == "body" else None
        if isinstance(e, Attr | Call) and _BODY.match(dotted(e)):
            return sc.entity
        if isinstance(e, Call) and isinstance(e.func, Attr) and e.func.name in ("parse", "model_dump", "dict", "validate", "validateAsync"):
            inner = e.args[0] if e.func.name in ("parse", "validate", "validateAsync") and e.args else e.func.base
            return self._container(inner, sc)
        return None

    def _candidates(self, e: Call) -> set[str]:
        """Stored entities that a query names: db.get(Order, id), Order.query..., prisma.order.findUnique(...)"""
        found = set()
        for x in walk(e):
            name = x.id if isinstance(x, Name) else x.name if isinstance(x, Attr) else ""
            if name in self.persisted:
                found.add(self.persisted[name])
        if not found:
            parts = dotted(e.func).split(".")[:-1]
            found = {entity_name(re.sub(r"(?i)_?(repository|repo|model|collection)$", "", p)) for p in parts} & self.entities
        return found

    def _loaded(self, e: Expr, name: str) -> str | None:
        if not isinstance(e, Call):
            return None
        own = entity_name(name)
        last = dotted(e.func).split(".")[-1]
        if last in ("count", "all", "scalars", "exists", "len"):
            return None
        if last in _LOADERS:
            found = self._candidates(e)
            if len(found) == 1:
                return next(iter(found))
        return own if own in self.entities and field_name(name) == own else None

    def _read(self, e: Expr | None, sc: Scope) -> Read | None:
        defaulted = integer = False
        for _ in range(12):
            if isinstance(e, Logic) and e.op == "or" and len(e.items) == 2 and isinstance(e.items[1], Const):
                e, defaulted = e.items[0], True
            elif isinstance(e, Call) and dotted(e.func).split(".")[-1] in _CONVERT and e.args:
                integer = integer or dotted(e.func).split(".")[-1] in ("int", "parseInt")
                e = e.args[0]
            elif isinstance(e, Call) and isinstance(e.func, Attr) and e.func.name in ("strip", "trim", "lower", "toLowerCase") and not e.args:
                e = e.func.base
            elif isinstance(e, Call) and isinstance(e.func, Attr) and e.func.name == "get" and e.args and text(e.args[0]):
                entity = self._container(e.func.base, sc)
                return Read(entity, text(e.args[0]), input=True, body=True, defaulted=defaulted or len(e.args) > 1, integer=integer) \
                    if entity is not None else None
            else:
                break
        if isinstance(e, Name):
            r = sc.fields.get(e.id)
            return replace(r, defaulted=r.defaulted or defaulted, integer=r.integer or integer) if r else None
        if not isinstance(e, Attr):
            return None
        entity = self._container(e.base, sc)
        if entity is not None:
            return Read(entity, e.name, input=True, body=True, defaulted=defaulted, integer=integer)
        if isinstance(e.base, Name) and e.base.id in sc.vars:
            kind, entity = sc.vars[e.base.id]
            # In validate(), clean() or a constructor the object's own fields are the input.
            own = kind == "self" and re.match(r"(clean|validate|_validate|__post_init__|full_clean)", sc.fn.name) is not None
            return Read(entity, e.name, var=e.base.id, input=own, integer=integer)
        return None

    # ------------------------------------------------------------ what is certain when a test gave `truth`
    def _facts(self, e: Expr, truth: bool, sc: Scope) -> list[tuple]:
        if isinstance(e, Not):
            return self._facts(e.item, not truth, sc)
        if isinstance(e, Logic):
            groups = [self._facts(x, truth, sc) for x in e.items]
            if (e.op == "and") == truth:  # each part has this value
                return [x for g in groups for x in g]
            return [("some", groups)]
        if isinstance(e, Cmp):
            return self._compared(e, truth, sc)
        if isinstance(e, Call):
            last, name = dotted(e.func).split(".")[-1], dotted(e.func)
            if last in ("includes", "has") and isinstance(e.func, Attr) and len(e.args) == 1:
                return self._member(e.args[0], e.func.base, truth, sc)
            if last == "equals" and isinstance(e.func, Attr) and len(e.args) == 1:
                return self._compared(Cmp("==", e.func.base, e.args[0]), truth, sc)
            if truth and _IS_ADMIN.search(name):
                return [("role", {"admin"})]
        if truth and isinstance(e, Attr) and _IS_ADMIN.search(dotted(e)) and re.search(_USER, dotted(e)):
            return [("role", {"admin"})]
        read = self._read(e, sc)
        return [("present", read)] if truth and read and read.body and not read.defaulted else []

    def _member(self, item: Expr, values: Expr, truth: bool, sc: Scope) -> list[tuple]:
        if not truth:
            return []
        given = self.state_list(values, sc.fn.file)
        if given:
            return self._is_one_of(item, given, sc)
        container = self._container(values, sc)
        if text(item) and container is not None:  # "email" in data
            return [("present", Read(container, text(item), input=True, body=True))]
        return []

    def _is_one_of(self, e: Expr, values: list[str], sc: Scope) -> list[tuple]:
        name = dotted(e)
        if _ROLE.search(name) and name.split(".")[0] not in sc.loaded:
            return [("role", {v.lower() for v in values})]
        read = self._read(e, sc)
        if read and read.var and is_status(read.name):
            return [("states", read, set(values))]
        return []

    def _measured(self, e: Expr, sc: Scope) -> tuple[Read, str] | None:
        if isinstance(e, Call) and dotted(e.func) == "len" and len(e.args) == 1:
            read, of = self._read(e.args[0], sc), "length"
        elif isinstance(e, Attr) and e.name == "length":
            read, of = self._read(e.base, sc), "length"
        else:
            read, of = self._read(e, sc), "value"
        return (read, of) if read and read.input else None

    def _compared(self, e: Cmp, truth: bool, sc: Scope) -> list[tuple]:
        op = e.op if truth else {"==": "!=", "!=": "==", "<": ">=", ">=": "<", ">": "<=", "<=": ">", "in": "not in", "not in": "in"}[e.op]
        left, right, f = e.left, e.right, sc.fn.file
        if op == "in":
            return self._member(left, right, True, sc)
        if op == "not in":
            return []
        if op in ("<", "<=", ">", ">="):
            if self.num(left, f) is not None:
                left, right, op = right, left, {"<": ">", "<=": ">=", ">": "<", ">=": "<="}[op]
            limit = self.num(right, f)
            if limit is not None:
                found = self._measured(left, sc)
                return [("bound", found[0], op, limit, found[1])] if found else []
            if op in (">", ">="):
                left, right, op = right, left, {">": "<", ">=": "<="}[op]
            read, stored = self._read(left, sc), self._arithmetic(right, sc)
            return [("relative", read, op, stored)] if read and read.input and stored else []
        if isinstance(left, Const) and not isinstance(right, Const):
            left, right = right, left
        if isinstance(right, Const) and right.value is None:
            read = self._read(left, sc) if op == "!=" else None
            return [("present", read)] if read and read.body and not read.defaulted else []
        if op != "==":
            return []
        value = self.state(right, f)
        if value is not None:
            return self._is_one_of(left, [value], sc)
        for a, b in ((left, right), (right, left)):
            if owner := self._owner_field(a, b, sc):
                return [("owner", *owner)]
        return []

    def _owner_field(self, a: Expr, b: Expr, sc: Scope) -> tuple[str, str] | None:
        a, b = without_text(a), without_text(b)
        if not (isinstance(a, Attr) and isinstance(a.base, Name) and a.base.id in sc.vars and _USER_ID.search(dotted(b))):
            return None
        kind, entity = sc.vars[a.base.id]
        if kind != "record" or not _OWNER.match(field_name(a.name)) or dotted(b).split(".")[0] == a.base.id:
            return None
        return entity, a.name

    def _arithmetic(self, e: Expr, sc: Scope, *, only: str | None = None) -> str | None:
        """Fields of stored records and numbers, in the language of rules. `only`: fields of this variable, without its name."""
        if (n := number(e)) is not None:
            return str(int(n)) if n.is_integer() else repr(n)
        if isinstance(e, Attr) and isinstance(e.base, Name) and re.fullmatch(r"[A-Za-z_]\w*", e.name):
            if only is not None:
                return e.name if e.base.id == only else None
            kind = sc.vars.get(e.base.id)
            return f"{kind[1]}.{e.name}" if kind and kind[0] == "record" and re.fullmatch(r"[a-z_]\w*", kind[1]) else None
        if isinstance(e, Bin):
            a, b = self._arithmetic(e.left, sc, only=only), self._arithmetic(e.right, sc, only=only)
            wrap = [f"({x})" if x and isinstance(part, Bin) else x for x, part in ((a, e.left), (b, e.right))]
            return f"{wrap[0]} {e.op} {wrap[1]}" if a and b else None
        if isinstance(e, Call):
            name = dotted(e.func)
            if name in ("Decimal", "Number", "float", "int", "parseFloat") and len(e.args) == 1:
                return self._arithmetic(e.args[0], sc, only=only)
            short = {"round": "round", "Math.round": "round", "max": "max", "min": "min", "Math.max": "max", "Math.min": "min", "abs": "abs",
                     "Math.abs": "abs"}.get(name)
            args = [self._arithmetic(a, sc, only=only) for a in e.args]
            if short and args and None not in args and not e.kwargs and (short in ("round", "abs") or len(args) > 1):
                return f"{short}({', '.join(a for a in args if a)})"
        return None

    # ------------------------------------------------------------ guards
    def _guard(self, sc: Scope, s: If, rejected: Rejection, bounds: dict) -> None:
        fn = sc.fn
        origin = f"{fn.owner}.{fn.name}" if fn.owner and fn.name else fn.name or self._via(sc) or "handler"
        self._enforced(sc, s)
        self._unique_guard(sc, s, rejected)
        facts = self._facts(s.test, False, sc)
        for fact in facts:
            kind = fact[0]
            if kind == "states":
                read = fact[1]
                sc.guards[read.var, field_name(read.name)] = (read.entity, fact[2])
            elif kind == "bound" and rejected.validation and fact[1].entity:
                read = fact[1]
                b = bounds.setdefault((read.entity, field_name(read.name), fact[4]), Bounds(
                    read.entity, read.name, origin, fn.file, s.line, fn.symbol and fn.name, Confidence.MEDIUM, fact[4], read.integer))
                b.items.append((fact[2], fact[3]))
            elif kind == "relative" and rejected.validation and fact[1].entity:
                self.limit(Bounds(fact[1].entity, fact[1].name, origin, fn.file, s.line, fn.name or None, Confidence.MEDIUM, items=[(fact[2], 0.0)]),
                           max_expression=fact[3])
            elif kind == "present" and rejected.validation and fact[1].entity:
                self.required(fact[1].entity, fact[1].name, origin, fn.file, s.line, symbol=fn.name or None, confidence=Confidence.MEDIUM)
            elif kind == "owner" and rejected.access:
                self._own(sc, fact[1], fact[2], s.line, privileged=False)
            elif kind == "role" and rejected.access:
                self._inline_role(sc, fact[1])
            elif kind == "some":
                self._alternatives(sc, fact[1], rejected, s.line)

    def _alternatives(self, sc: Scope, groups: list[list[tuple]], rejected: Rejection, line: int) -> None:
        """if order.user_id != user.id and not user.is_admin: at least one of the parts is known to hold."""
        singles = [g[0] if len(g) == 1 else None for g in groups]
        if None in singles or not singles:
            return
        if all(x[0] == "states" for x in singles) and len({(x[1].var, x[1].name) for x in singles}) == 1:
            read = singles[0][1]
            sc.guards[read.var, field_name(read.name)] = (read.entity, set().union(*(x[2] for x in singles)))
        if not rejected.access:
            return
        roles = set().union(*(x[1] for x in singles if x[0] == "role"))
        owners = [x for x in singles if x[0] == "owner"]
        if len(owners) == 1 and all(x[0] in ("role", "owner") for x in singles):
            self._own(sc, owners[0][1], owners[0][2], line, privileged=True)
        elif all(x[0] == "role" for x in singles):
            self._inline_role(sc, roles)

    def _branch(self, sc: Scope, s: If) -> None:
        """if order.status == "paid": order.status = "shipped" """
        inner = replace(sc, vars=dict(sc.vars), fields=dict(sc.fields), values=dict(sc.values), guards=dict(sc.guards), loaded=set(sc.loaded),
                        lookups=dict(sc.lookups))
        for fact in self._facts(s.test, True, sc):
            if fact[0] == "states":
                inner.guards[fact[1].var, field_name(fact[1].name)] = (fact[1].entity, fact[2])
        for x in s.body:
            if isinstance(x, Assign):
                self._move(inner, x.target, x.value, x.line)
                self._writes(inner, x.value, x.line)
                self._bind(inner, x)
            elif isinstance(x, Do):
                self._writes(inner, x.value, x.line)
            else:
                break

    def _own(self, sc: Scope, entity: str, owner: str, line: int, *, privileged: bool) -> None:
        routes = [f"{r.method} {r.path}" for r in sc.routes if r.method and "{" in r.path]
        old = self.owned.get((entity, owner))
        if old:
            self.owned[entity, owner] = ([*old[0], *routes], old[1] or privileged, *old[2:])
        else:
            self.owned[entity, owner] = (routes, privileged, sc.fn.file, line, sc.fn.name)

    def _inline_role(self, sc: Scope, roles: set[str]) -> None:
        for r in sc.routes:
            if r.method and self.reached.get(id(sc.fn)) and (r.handler == sc.fn.symbol or sc.fn.enclosing == r.ref.line_start):
                key = (r.method, r.path)
                old = self.inline_roles.get(key)
                self.inline_roles[key] = (old[0] & roles if old else set(roles), sc.fn.file)

    # ------------------------------------------------------------ uniqueness
    def _conditions(self, e: Call) -> list[tuple[str, Expr, str]]:
        """(field, value, operator) of a query, from filter_by(a=b), filter(X.a == b), where({a: b})."""
        out = []
        for c in walk(e):
            if not isinstance(c, Call):
                continue
            last = dotted(c.func).split(".")[-1]
            if last in ("filter_by", "filter", "get", "exists", "exclude", "get_object_or_404", "first_or_404"):
                out += [(k, v, "!=" if last == "exclude" else "==") for k, v in c.kwargs.items()]
            if last in ("filter", "where", "and_"):
                for a in c.args:
                    if isinstance(a, Cmp):
                        out.append((a.left.name, a.right, a.op) if isinstance(a.left, Attr) else ("?", a, "?"))
                    elif not (isinstance(a, Call) and dotted(a.func).split(".")[-1] == "and_"):
                        out.append(("?", a, "?"))
            if last in ("findOne", "findUnique", "findFirst", "findOneBy", "exists", "where", "findFirstOrThrow", "findUniqueOrThrow", "findOneOrFail"):
                for a in c.args:
                    if isinstance(a, Map):
                        where = a.get("where")
                        chosen = where if isinstance(where, Map) else a
                        out += [(text(k), v, "==") if text(k) and not isinstance(v, Map) else ("?", v, "?") for k, v in chosen.pairs]
                        out += [] if chosen.complete else [("?", chosen, "?")]
        return out

    def _lookup(self, e: Expr, sc: Scope) -> tuple[str, list[str]] | None:
        """A search for a record with the same values as the input."""
        if not isinstance(e, Call):
            return None
        sql = next((m for x in walk(e) if (m := re.search(
            r"(?i)^\s*select\s[\s\S]*?\sfrom\s+[\"`]?(\w+)[\"`]?\s+where\s+([\w\s=?%:$]+?)(?:\s+limit\s+1)?;?\s*$", text(x)))), None)
        if sql:
            parts = [re.fullmatch(r"(\w+)\s*=\s*(\?|%s|:\w+|\$\d+)", p.strip()) for p in re.split(r"(?i)\s+and\s+", sql[2])]
            entity = self.tables.get(sql[1].lower()) or entity_name(sql[1])
            return (entity, [p[1] for p in parts if p]) if None not in parts else None
        found, conditions = self._candidates(e), self._conditions(e)
        if len(found) != 1 or not conditions:
            return None
        fields = []
        for name, v, op in conditions:
            if op == "!=" and field_name(name) in ("id", "pk"):  # every record but this one
                continue
            if op != "==" or "__" in name.replace("__iexact", "") or isinstance(v, Const) or self.state(v, sc.fn.file) or name in ("id", "pk", "_id"):
                return None
            fields.append(name.replace("__iexact", ""))
        return (next(iter(found)), fields) if fields else None

    def _unique_guard(self, sc: Scope, s: If, rejected: Rejection) -> None:
        if not (rejected.validation and (rejected.code == 409 or _EXISTS.search(" ".join([*words(rejected.name), rejected.text])))):
            return
        test = s.test
        if isinstance(test, Cmp) and test.op == "!=" and test.right == Const(None):
            test = test.left
        hit = sc.lookups.get(test.id) if isinstance(test, Name) else (*found, s.line) if (found := self._lookup(test, sc)) else None
        if hit and self._creates(sc.fn, hit[0]):
            self.unique(hit[0], hit[1], sc.fn.file, hit[2], symbol=sc.fn.name or None, confidence=Confidence.MEDIUM)

    def _creates(self, fn: Function, entity: str) -> bool:
        """The function makes such a record. Else the search was for something that forbids the action, such as a ban."""
        for e in expressions(fn.body):
            if isinstance(e, Call):
                parts = dotted(e.func).split(".")
                if self.persisted.get(parts[-1]) == entity:
                    return True
                if parts[-1] in ("create", "insert", "insertOne", "create_user", "save", "add") and entity in {
                        entity_name(re.sub(r"(?i)_?(repository|repo|model)$", "", p)) for p in parts[:-1]}:
                    return True
            if m := re.match(r"(?i)\s*insert\s+into\s+[\"`]?(\w+)", text(e)):
                if (self.tables.get(m[1].lower()) or entity_name(m[1])) == entity:
                    return True
        return False

    def _ownership_filter(self, sc: Scope, e: Call) -> None:
        """filter_by(id=order_id, user_id=current_user.id) in a route that names one record."""
        routes = [r for r in sc.routes if r.method and "{" in r.path]
        if not routes:
            return
        entity, owner = "", ""
        given = next((t for a in e.args[:1] if re.match(r"(?i)\s*(select|update|delete)\b", t := text(a))), "")
        if given:
            m = re.search(r"(?i)(?:from|update)\s+[\"`]?(\w+)[\"`]?[\s\S]*?\bwhere\s+([\s\S]+)$", given)
            columns = re.findall(r"(\w+)\s*=\s*(?:\?|%s|:\w+|\$\d+)", m[2]) if m and not re.search(r"(?i)\bor\b", m[2]) else []
            mine = [c for c in columns if _OWNER.match(field_name(c))]
            passed = [x for a in e.args[1:] for x in walk(a) if isinstance(x, Attr | Name) and _USER_ID.search(dotted(x))]
            if "id" in columns and len(mine) == 1 and passed:
                entity, owner = self.tables.get(m[1].lower()) or entity_name(m[1]), mine[0]
        elif dotted(e.func).split(".")[-1] in _LOADERS | {"filter_by", "filter", "where"}:
            conditions, found = self._conditions(e), self._candidates(e)
            mine = [n for n, v, op in conditions if op == "==" and _OWNER.match(field_name(n)) and _USER_ID.search(dotted(without_text(v)))]
            if len(found) == 1 and len(mine) == 1 and any(n in ("id", "pk", "_id") for n, _, op in conditions if op == "=="):
                entity, owner = next(iter(found)), mine[0]
        if entity and {resource(r.path) for r in routes} == {entity}:
            self._own(sc, entity, owner, sc.fn.line, privileged=False)

    # ------------------------------------------------------------ states
    def _record_move(self, sc: Scope, entity: str, name: str, sources: set[str], to: str, line: int) -> None:
        for source in sorted(sources - {to}):
            self.raw_fields.setdefault((entity, field_name(name)), name)
            move = Move(source, to, self._via(sc), sc.fn.file, line, sc.fn.name)
            known = self.moves.setdefault((entity, field_name(name)), [])
            if not any((x.source, x.to, x.via) == (source, to, move.via) for x in known):
                known.append(move)

    def _move(self, sc: Scope, target: Expr, value: Expr, line: int) -> None:
        """order.status = "shipped", after a guard on the status."""
        if not (isinstance(target, Attr) and isinstance(target.base, Name) and is_status(target.name)):
            return
        key = (target.base.id, field_name(target.name))
        guard, to = sc.guards.pop(key, None), self.state(value, sc.fn.file)
        if guard and to:
            self._record_move(sc, guard[0], target.name, guard[1], to, line)

    def _writes(self, sc: Scope, e: Expr, line: int) -> None:
        """order.update({status: "shipped"}), prisma.order.update({data: {status: "shipped"}}), UPDATE orders SET status = 'shipped'"""
        for c in walk(e):
            if not isinstance(c, Call):
                continue
            for a in c.args:
                self._sql_move(sc, a, line, guarded=True)
            if not (isinstance(c.func, Attr) and c.func.name in ("update", "updateOne", "findByIdAndUpdate", "findOneAndUpdate")):
                continue
            base = dotted(c.func.base)
            entity = sc.vars[base][1] if base in sc.vars and sc.vars[base][0] == "record" else next(iter(found)) if len(
                found := self._candidates(c)) == 1 else ""
            for a in c.args:
                if not isinstance(a, Map) or not entity:
                    continue
                changed = a.get("data", "$set")
                for k, v in (changed if isinstance(changed, Map) else a).pairs:
                    to = self.state(v, sc.fn.file)
                    if is_status(text(k)) and to:
                        for (var, name), (owner, sources) in list(sc.guards.items()):
                            if owner == entity and name == field_name(text(k)):
                                self._record_move(sc, entity, name, sources, to, line)
                                del sc.guards[var, name]

    def _sql_move(self, sc: Scope, e: Expr, line: int, *, guarded: bool = False) -> None:
        m = _UPDATE.match(text(e))
        if not m:
            return
        to = [(c, v) for c, v in re.findall(r"(\w+)\s*=\s*'(\w[\w -]*)'", m[2]) if is_status(c)]
        if len(to) != 1:
            return
        entity, where = self.tables.get(m[1].lower()) or entity_name(m[1]), m[3] or ""
        column, value = to[0]
        named = re.findall(rf"(?i)\b{column}\s*=\s*'([^']+)'", where)
        several = re.search(rf"(?i)\b{column}\s+in\s*\(([^)]*)\)", where)
        if several:
            named += re.findall(r"'([^']+)'", several[1])
        if re.search(r"(?i)\b(or|not)\b", where):
            return
        if named and not guarded:
            self._record_move(sc, entity, column, set(named), value, line)
        elif guarded and not named:
            for (var, name), (owner, sources) in list(sc.guards.items()):
                if owner == entity and name == field_name(column):
                    self._record_move(sc, entity, name, sources, value, line)
                    del sc.guards[var, name]

    def _transition_tables(self) -> Iterator[Table]:
        for path, body in self.top.items():
            f = self.repo.files[path]
            inside = [s for defined in self.classes.values() for g, cls in defined if g is f for s in class_assigns(cls)]
            for s in [*body, *inside]:
                if not (isinstance(s, Assign) and isinstance(s.target, Name) and _TABLE_NAME.search(s.target.id)):
                    continue
                value, moves, sources, enum = self.unwrap(s.value), [], [], ""
                if isinstance(value, Map) and value.complete:
                    for k, v in value.pairs:
                        # In JavaScript [Status.PAID]: [...] and in Python Status.PAID: [...]
                        source = self.state(k, f)
                        single = self.state(v, f)
                        to = [single] if single else [] if isinstance(v, Const) and v.value is None else self.state_list(v, f)
                        if source is None or to is None:
                            break
                        enum = enum or (dotted(k.base).split(".")[-1] if isinstance(k, Attr) else "")
                        sources.append(source)
                        moves += [(source, x) for x in to]
                    else:
                        states = list(dict.fromkeys([*sources, *(b for _, b in moves)]))
                        if len(states) >= 2 and moves:
                            yield Table(s.target.id, f, s.line, moves, states, enum)
                elif isinstance(value, Seq) and value.items and all(isinstance(x, Seq) and len(x.items) == 2 for x in value.items):
                    pairs = [self.state_list(x, f) for x in value.items]
                    if None not in pairs:
                        moves = [(a, b) for a, b in pairs]
                        yield Table(s.target.id, f, s.line, moves, list(dict.fromkeys(x for p in moves for x in p)))

    def _table_of(self, e: Expr, sc_values: dict[str, Expr], f: SourceFile, depth: int = 0) -> Table | None:
        for x in walk(e):
            name = x.id if isinstance(x, Name) else x.name if isinstance(x, Attr) else ""
            if isinstance(x, Name) and depth < 2 and name in sc_values and (hit := self._table_of(sc_values[name], {}, f, depth + 1)):
                return hit
            hits = [t for t in self.tables_found if t.name == name]
            local = [t for t in hits if t.file is f]
            if local or len(hits) == 1:
                return (local or hits)[0]
            if isinstance(x, Call) and (t := self.checkers.get(dotted(x.func).split(".")[-1])):
                return t
        return None

    def _checkers(self) -> None:
        """def can_change(a, b): return b in TRANSITIONS[a]"""
        self.checkers: dict[str, Table] = {}
        for fn in self.functions if self.tables_found else ():
            values = {s.target.id: s.value for s in fn.body if isinstance(s, Assign) and isinstance(s.target, Name)}
            for s in fn.body:
                if isinstance(s, Exit) and s.kind == "return" and s.value is not None and fn.name and not rejection([s]) and \
                        self._membership(s.value, True) and (t := self._table_of(s.value, values, fn.file)):
                    self.checkers[fn.name] = t
                    if fn.owner and entity_name(fn.owner) in self.entities:
                        for x in walk(s.value):
                            if isinstance(x, Attr) and dotted(x.base) in ("self", "this") and is_status(x.name):
                                t.entity, t.field = entity_name(fn.owner), x.name

    def _membership(self, e: Expr, truth: bool) -> bool:
        """Whether `e` having this value means that something is in a list."""
        if isinstance(e, Not):
            return self._membership(e.item, not truth)
        if isinstance(e, Cmp):
            return e.op == ("in" if truth else "not in")
        if isinstance(e, Logic):
            return (e.op == "and") == truth and any(self._membership(x, truth) for x in e.items)
        if isinstance(e, Call):
            last = dotted(e.func).split(".")[-1]
            return truth and (last in ("includes", "has") or last in getattr(self, "checkers", {}))
        return False

    def _enforced(self, sc: Scope, s: If) -> None:
        """if new not in TRANSITIONS[order.status]: raise ..."""
        if not self.tables_found or not self._membership(s.test, False):
            return
        t = self._table_of(s.test, sc.values, sc.fn.file)
        if t is None:
            return
        t.enforced = True
        seen = [s.test, *(sc.values[x.id] for x in walk(s.test) if isinstance(x, Name) and x.id in sc.values)]
        for x in (x for e in seen for x in walk(e)):
            if isinstance(x, Attr) and is_status(x.name) and isinstance(x.base, Name) and x.base.id in sc.vars and not t.entity:
                kind, entity = sc.vars[x.base.id]
                if kind != "body":
                    t.entity, t.field = entity, x.name

    def _named_entity(self, t: Table) -> None:
        """OrderStatus and ORDER_TRANSITIONS both say `order`."""
        for name in (t.enum, t.name):
            left = [w for w in words(name) if w not in ("status", "statuses", "state", "states", "stage", "phase", "transition", "transitions", "allowed",
                                                        "valid", "next", "map", "machine", "flow", "changes", "moves", "graph", "enum", "the")]
            entity = entity_name("_".join(left)) if left else ""
            if not t.entity and entity in self.entities and entity not in GENERIC:
                t.entity = entity
        if t.entity and not t.field:
            fields = [n for e, n in self.states if e == t.entity]
            t.field = fields[0] if len(set(fields)) == 1 else "status"

    def _emit_transitions(self) -> None:
        covered: dict[tuple[str, str], Table] = {}
        for t in self.tables_found:
            self._named_entity(t)
            if not t.entity:
                continue
            key = (t.entity, field_name(t.field))
            vias: dict[tuple[str, str], str] = {}
            for x in self.moves.get(key, []):
                vias.setdefault((x.source, x.to), x.via)
            declared = self._declared_states(key)
            states = list(dict.fromkeys([*t.states, *(declared.values if declared else [])]))
            self.transitions(f"transitions:{key[0]}.{key[1]}:{t.name}", TransitionRule(
                entity=t.entity, field=t.field, states=states, initial=[i for i in (declared.initial if declared else []) if i in states],
                allowed=[StateChange(source=a, to=b, via=vias.get((a, b), "")) for a, b in dict.fromkeys(t.moves)], complete=t.enforced),
                t.file, t.line, confidence=Confidence.HIGH if t.enforced else Confidence.LOW)
            covered[key] = t
        for key in sorted({*self.states, *self.moves}):
            moves, declared = self.moves.get(key, []), self._declared_states(key)
            t = covered.get(key)
            if t and all((x.source, x.to) in t.moves for x in moves):
                continue
            states = list(dict.fromkeys([*(declared.values if declared else []), *(s for x in moves for s in (x.source, x.to))]))
            first = moves[0] if moves else None
            where = (first.file, first.line, first.symbol) if first else (declared.file, declared.line, declared.symbol)
            self.transitions(f"transitions:{key[0]}.{key[1]}", TransitionRule(
                entity=key[0], field=self.raw_fields.get(key, key[1]), states=states, initial=declared.initial if declared else [],
                allowed=[StateChange(source=x.source, to=x.to, via=x.via) for x in sorted(moves, key=lambda x: (x.source, x.to, x.via))]),
                where[0], where[1], symbol=where[2], confidence=Confidence.MEDIUM if moves else Confidence.HIGH)

    def _declared_states(self, key: tuple[str, str]):
        found = self.states.get(key, [])
        return next((s for s in found if s.persisted), max(found, key=lambda s: len(s.values)) if found else None)

    # ------------------------------------------------------------ totals
    def _add_sum(self, entity: str, name: str, right: str | None, fields: set[str], f: SourceFile, line: int, symbol: str) -> None:
        if entity and right and len(fields) >= 2 and name not in fields and _TOTAL.search(field_name(name)) and re.fullmatch(r"[A-Za-z_]\w*", name):
            self.sums.setdefault((entity, name), {}).setdefault(right, (f, line, symbol))

    def _sum(self, sc: Scope, s: Assign) -> None:
        """order.total = order.subtotal - order.discount"""
        t = s.target
        if not (isinstance(t, Attr) and isinstance(t.base, Name) and t.base.id in sc.vars and sc.vars[t.base.id][0] != "body"):
            return
        if isinstance(self.unwrap(s.value), Bin | Call):
            fields = {x.name for x in walk(s.value) if isinstance(x, Attr) and dotted(x.base) == t.base.id}
            self._add_sum(sc.vars[t.base.id][1], t.name, self._arithmetic(s.value, sc, only=t.base.id), fields, sc.fn.file, s.line, sc.fn.name)

    def _constructed_sum(self, sc: Scope, e: Call, fn: Function) -> None:
        """Order(subtotal=subtotal, discount=discount, total=subtotal - discount)"""
        entity = self.persisted.get(dotted(e.func).split(".")[-1])
        given = dict(e.kwargs)
        if not entity and dotted(e.func).split(".")[-1] == "create" and e.args and isinstance(e.args[0], Map):  # Order.create({...})
            found, body = self._candidates(e), e.args[0].get("data")
            pairs = body if isinstance(body, Map) else e.args[0]
            entity, given = (next(iter(found)) if len(found) == 1 else None), {text(k): v for k, v in pairs.pairs if text(k)}
        if not entity:
            return
        names = {v.id: k for k, v in given.items() if isinstance(v, Name)}
        for name, value in given.items():
            value = sc.values.get(value.id, value) if isinstance(value, Name) and _TOTAL.search(field_name(name)) else value
            if not isinstance(value, Bin | Call):
                continue
            used = {x.id for x in walk(value) if isinstance(x, Name)} - {"round", "max", "min", "abs", "Decimal", "Math", "float", "int", "Number"}
            if used and used <= names.keys():
                right = self._arithmetic(as_fields(value, names), sc, only="$")
                self._add_sum(entity, name, right, {names[n] for n in used}, fn.file, fn.line, fn.name)

    # ------------------------------------------------------------ roles
    def _permissions(self) -> None:
        for r in self.routes:
            if not r.method or r.method in ("HEAD", "OPTIONS", "WEBSOCKET") or r.ref.path not in self.repo.files or not self.product(r.ref.path):
                continue
            required = [roles for g in r.auth if (roles := self._guard_roles(g))]
            confidence = Confidence.HIGH
            if inline := self.inline_roles.get((r.method, r.path)):
                required.append(inline[0])
                confidence = Confidence.MEDIUM
            roles = set.intersection(*required) if required else set()
            if roles:  # two guards that no role satisfies together are not understood
                self.permission(r, sorted(roles), confidence, self.repo.files[r.ref.path])

    def _guard_roles(self, guard: str) -> set[str] | None:
        name, _, rest = guard.partition("(")
        last = name.split(".")[-1]
        body = self._guard_body(last)
        # A role that includes higher ones: who else may call it is not said here.
        if re.search(r"(?i)hierarch|\brank|level|weight|>=|<=|indexOf|\.index\(|implies|inherit", body) or re.search(r"(?i)min_?role|at_?least|_or_", last):
            return None
        if re.search(r"(?i)[a-z]Or[A-Z]", last):
            return None
        args = [a.strip().strip("'\"") for a in rest.rstrip(")").split(",") if a.strip()]
        if _ROLE_GUARD.match("_".join(words(last))) or _ROLE_GUARD.match(last):
            roles = {re.sub(r"(?i)^role_", "", a).lower() for a in args}
            if not roles or not all(re.fullmatch(r"[a-z][a-z0-9_-]*", x) for x in roles):
                return None
            if re.search(r"['\"]admin['\"]", body):
                roles.add("admin")
            return roles
        parts = set(words(last))
        if not args and "admin" in parts and parts <= _ADMIN_WORDS:
            return {"admin"}
        return None

    def _guard_body(self, name: str) -> str:
        found = [s.ref.excerpt or "" for f in self.repo.files.values() for s in f.symbols if s.name == name]
        return "\n".join(found[:5])


# ---------------------------------------------------------------- helpers
def without_text(e: Expr) -> Expr:
    """order.user.toString(), String(order.userId) and str(order.user_id) are the value itself."""
    while isinstance(e, Call):
        if isinstance(e.func, Attr) and e.func.name == "toString" and not e.args:
            e = e.func.base
        elif dotted(e.func) in ("String", "str", "int", "Number") and len(e.args) == 1:
            e = e.args[0]
        else:
            break
    return e


def as_fields(e: Expr, names: dict[str, str]) -> Expr:
    """Local names become the fields that they fill: $ stands for the record."""
    if isinstance(e, Name) and e.id in names:
        return Attr(Name("$"), names[e.id])
    if isinstance(e, Bin):
        return Bin(e.op, as_fields(e.left, names), as_fields(e.right, names))
    if isinstance(e, Call):
        return Call(e.func, [as_fields(a, names) for a in e.args], dict(e.kwargs))
    return e


def class_assigns(cls) -> list[Assign]:
    from .rules_ir import py_block

    return [s for s in py_block([b for b in cls.body if type(b).__name__ in ("Assign", "AnnAssign")]) if isinstance(s, Assign)]


def rejection(body: list) -> Rejection | None:
    """How a block refuses, when that is the last thing it does. None when it does something else."""
    if not body:
        return None
    last = body[-1]
    # res.status(400).send("..."); return;
    if isinstance(last, Exit) and last.kind == "return" and last.value is None and len(body) > 1 and isinstance(body[-2], Do):
        last = body[-2]
    value = last.value if isinstance(last, Exit | Do) else None
    if value is None:
        return None
    said = " ".join(text(x) for x in walk(value) if text(x))
    code = answer_code(value)
    if isinstance(last, Exit) and last.kind == "raise":
        name = dotted(value).split(".")[-1]
        if name in _FAULTS or (code is not None and not 400 <= code < 500) or not name:
            return None
        return Rejection(code if code is not None else {"Http404": 404}.get(name), name, said)
    if code is None or not 400 <= code < 500:
        return None
    return Rejection(code, "", said)


_BY_NAME = {"HttpResponseBadRequest": 400, "HttpResponseForbidden": 403, "HttpResponseNotFound": 404, "BadRequestException": 400,
            "BadRequest": 400, "Conflict": 409, "ConflictException": 409, "Forbidden": 403, "ForbiddenException": 403, "NotFound": 404,
            "NotFoundException": 404, "UnprocessableEntityException": 422, "Unauthorized": 401, "UnauthorizedException": 401}


def answer_code(e: Expr) -> int | None:
    """The HTTP status of an answer or an exception."""
    if isinstance(e, Seq) and len(e.items) >= 2 and isinstance(n := number(e.items[1]), float) and 100 <= n < 600:
        return int(n)  # return {"error": "..."}, 400
    for x in walk(e):
        if isinstance(x, Map):
            n = number(x.get("status", "statusCode", "status_code"))
            if n is not None and 100 <= n < 600:
                return int(n)
        if not isinstance(x, Call):
            continue
        name = dotted(x.func).split(".")[-1]
        if name in _BY_NAME:
            return _BY_NAME[name]
        given = next((x.kwargs[k] for k in ("status_code", "status", "code") if k in x.kwargs), None)
        if given is None and x.args and (name in ("status", "sendStatus", "abort", "throw", "code", "error") or re.search(
                r"(?i)(http|api|app|response)\w*(error|exception)$|^(createError|HTTPException)$", name)):
            given = next((a for a in x.args if number(a) is not None or re.search(r"HTTP_\d{3}", dotted(a))), None)
        n = number(given)
        if n is None and (m := re.search(r"HTTP_(\d{3})", dotted(given))):
            n = float(m[1])
        if n is not None and 100 <= n < 600:
            return int(n)
    return None


def extract(repo: Repo, py: PythonCode, js: JsCode, resolver: Resolver, routes: list[RouteInfo], models: list[ModelInfo]) -> list[SourceRule]:
    try:
        return Rules(repo, py, js, resolver, routes, models).extract()
    except Exception as e:  # unusual code must not cost the customer the rest of the analysis
        log.exception("business_rules_failed")
        repo.note(f"Business rules could not be read ({type(e).__name__}).")
        return []
