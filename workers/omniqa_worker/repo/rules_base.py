"""What the readers of declared constraints and of code share: names, constants, enums and the rules found so far."""

import ast
import hashlib
import re
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ModelInfo, RouteInfo, SourceRef
from omniqa_contracts.enums import Confidence
from omniqa_contracts.naming import entity_name, field_name, words
from omniqa_contracts.quality import (
    FormulaRule,
    LimitRule,
    OwnershipRule,
    PermissionRule,
    RequiredRule,
    Rule,
    SourceRule,
    TransitionRule,
    UniqueRule,
)

from .index import Repo, Resolver, SourceFile, _descend, node_text, string_value
from .js_code import _TEST, JsCode
from .python_code import PythonCode, _is_test_file
from .rules_ir import (
    Assign,
    Attr,
    Call,
    Const,
    Expr,
    Function,
    Map,
    Name,
    Seq,
    dotted,
    js_functions,
    js_toplevel,
    number,
    py_block,
    py_expr,
    py_functions,
    text,
)

MAX_RULES = 2000
_STATUS = re.compile(r"(^|_)(status|state|stage|phase)$")
# Technical numbers. A limit on them says nothing about the business.
TECHNICAL = re.compile(r"^(page|limit|offset|size|per_page|page_size|page_number|cursor|skip|take|top|sort|order_by|timeout.*|.*_timeout|retr.*|"
                       r"attempts?|max_.*|min_.*|depth|index|width|height|port|status_code|code|id|pk|.*_id|.*hash|.*token|.*secret|.*_key|lat|lng|"
                       r"latitude|longitude|x|y|z|i|j|n)$")
GENERIC = {"request", "response", "state", "status", "base", "config", "setting", "settings", "option", "options", "prop", "props", "error",
           "result", "context", "app", "test", "main", "util", "item_type", "exception", "meta", "enum", "type", "mixin", "service", "client",
           "router", "controller", "handler", "manager", "repository", "factory", "query", "session", "id"}
_SKIP_PATH = re.compile(r"(^|/)(tests?|__tests__|spec|specs|fixtures?|examples?|docs|e2e|cypress|mocks?|__mocks__|stories|benchmarks?)/|"
                        r"\.(stories|config|d)\.[cm]?[jt]sx?$|(^|/)conftest\.py$")


def is_status(name: str) -> bool:
    return bool(_STATUS.search(field_name(name)))


def label(name: str) -> str:
    return " ".join(words(name)) or name


def plain(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def listed(items) -> str:
    return ", ".join(items)


@dataclass
class States:
    values: list[str]
    initial: list[str]
    file: SourceFile
    line: int
    symbol: str | None
    persisted: bool


@dataclass
class Bounds:
    """The limits of one field that one class or one function states."""

    entity: str
    field: str
    origin: str
    file: SourceFile
    line: int
    symbol: str | None
    confidence: Confidence
    of: str = "value"
    integer: bool = False
    items: list[tuple[str, float]] = field(default_factory=list)


class Facts:
    def __init__(self, repo: Repo, py: PythonCode, js: JsCode, resolver: Resolver, routes: list[RouteInfo], models: list[ModelInfo]):
        self.repo, self.py, self.js, self.resolver = repo, py, js, resolver
        self.routes = [r for r in routes if r.kind == "backend"]
        self.found: dict[str, SourceRule] = {}
        self.states: dict[tuple[str, str], list[States]] = {}
        self.raw_fields: dict[tuple[str, str], str] = {}  # as the code spells them
        self.enums: dict[str, dict[str, str] | None] = {}  # None = two different ones share the name
        self.strings: dict[tuple[str, str], str] = {}
        self.numbers: dict[tuple[str, str], float] = {}
        self.persisted = {m.name: entity_name(m.name) for m in models if m.name[:1].isupper()}
        self.tables = {m.table.lower(): entity_name(m.name) for m in models if m.table}
        self.entities = {entity_name(m.name) for m in models} - GENERIC - {""}
        self.py_files = {p: t for p, t in py.trees.items() if self.product(p)}
        self.js_files = [f for f in js.files if self.product(f.path)]
        self.top: dict[str, list] = {}
        self.functions: list[Function] = []
        for p, t in list(self.py_files.items()):
            self._parse_file(repo.files[p], lambda f, t=t: (py_block(t.body), py_functions(f, t)))
        for f in self.js_files:
            self._parse_file(f, lambda f: (js_toplevel(f), js_functions(f)))
        self.py_files = {p: t for p, t in self.py_files.items() if p in self.top}
        self.js_files = [f for f in self.js_files if f.path in self.top]
        self.classes: dict[str, list[tuple[SourceFile, ast.ClassDef]]] = {}
        for p, t in self.py_files.items():
            for n in ast.walk(t):
                if isinstance(n, ast.ClassDef):
                    self.classes.setdefault(n.name, []).append((repo.files[p], n))
                    if any(isinstance(b, ast.AnnAssign) for b in n.body):
                        self.entities.add(entity_name(n.name))
        for f in self.js_files:
            self.entities |= {entity_name(s.name) for s in f.symbols if s.kind in ("class", "interface", "type")}
        self.entities -= GENERIC | {""}
        self._constants()

    def _parse_file(self, f: SourceFile, parse) -> None:
        try:
            top, functions = parse(f)
        except RecursionError:
            self.repo.note(f"{f.path}: no business rules were read, because the code is nested too deeply.")
            return
        self.top[f.path] = top
        self.functions += functions

    @staticmethod
    def product(path: str) -> bool:
        return not (_SKIP_PATH.search(path) or _is_test_file(path) or _TEST.search(path))

    # ------------------------------------------------------------ constants
    def _enum(self, name: str, members: dict[str, str]) -> None:
        if len(members) >= 2:
            self.enums[name] = members if self.enums.get(name, members) == members else None

    def _constants(self) -> None:
        for name, defined in self.classes.items():
            for _, cls in defined:
                kinds = {py_name(b) for b in cls.bases}
                if not kinds & {"Enum", "StrEnum", "TextChoices"}:
                    continue
                members: dict[str, str] | None = {}
                for b in cls.body:
                    if not (isinstance(b, ast.Assign) and isinstance(b.targets[0], ast.Name)) or b.targets[0].id.startswith("_"):
                        continue
                    v = py_expr(b.value)
                    v = v.items[0] if isinstance(v, Seq) and v.items else v  # PAID = "paid", "Paid"
                    if isinstance(v, Call) and dotted(v.func).endswith("auto") and "StrEnum" in kinds:
                        v = Const(b.targets[0].id.lower())
                    if not text(v):
                        members = None  # numbers, or computed
                        break
                    members[b.targets[0].id] = text(v)
                if members:
                    self._enum(name, members)
        for f in self.js_files:
            for n in _descend(f.tree.root_node, {"enum_declaration", "type_alias_declaration"}):
                name = node_text(n.child_by_field_name("name"))
                if n.type == "type_alias_declaration":
                    value = node_text(n.child_by_field_name("value"))
                    if re.fullmatch(r"\s*\|?\s*(['\"][\w -]+['\"]\s*\|?\s*)+", value):
                        self._enum(name, {v: v for v in re.findall(r"['\"]([\w -]+)['\"]", value)})
                    continue
                body = n.child_by_field_name("body")
                entries = [c for c in body.named_children if c.type != "comment"] if body is not None else []
                values = {node_text(c.child_by_field_name("name")): string_value(c.child_by_field_name("value"))
                          for c in entries if c.type == "enum_assignment"}
                if len(values) == len(entries) and all(values.values()):
                    self._enum(name, values)
        for path, body in self.top.items():
            for s in body:
                if not (isinstance(s, Assign) and isinstance(s.target, Name)):
                    continue
                name, v = s.target.id, self.unwrap(s.value)
                if text(v):
                    self.strings[path, name] = text(v)
                elif (n := number(v)) is not None:
                    self.numbers[path, name] = n
                elif isinstance(v, Map) and v.complete and set(words(name)) & {"status", "statuses", "state", "states", "stage", "phase"} \
                        and all(text(k) and text(x) for k, x in v.pairs):
                    self._enum(name, {text(k): text(x) for k, x in v.pairs})
        for tree in self.py_files.values():
            for s in tree.body:  # OrderStatus = Literal["open", "closed"]
                if isinstance(s, ast.Assign) and isinstance(s.targets[0], ast.Name) and (values := literal_values(s.value)):
                    self._enum(s.targets[0].id, {v: v for v in values})

    @staticmethod
    def unwrap(e: Expr) -> Expr:
        """Object.freeze({...}), MappingProxyType({...}), frozenset({...}), new Set([...])"""
        while isinstance(e, Call) and len(e.args) == 1 and dotted(e.func).split(".")[-1] in (
                "freeze", "MappingProxyType", "frozenset", "set", "Set", "tuple", "list", "dict", "cast"):
            e = e.args[0]
        return e

    def _constant(self, table: dict, e: Expr | None, f: SourceFile):
        if not isinstance(e, Name):
            return None
        if (f.path, e.id) in table:
            return table[f.path, e.id]
        hit = self.resolver.name(f, e.id)
        return table.get((hit[0], hit[1] or e.id)) if hit else None

    def num(self, e: Expr | None, f: SourceFile) -> float | None:
        n = number(e)
        return n if n is not None else self._constant(self.numbers, e, f)

    def state(self, e: Expr | None, f: SourceFile) -> str | None:
        """The text behind "paid", OrderStatus.PAID, OrderStatus.PAID.value or a constant."""
        if isinstance(e, Const):
            return text(e) or None
        if isinstance(e, Attr) and e.name == "value":
            e = e.base
        if isinstance(e, Attr):
            members = self.enums.get(dotted(e.base).split(".")[-1])
            return members.get(e.name) if members else None
        return self._constant(self.strings, e, f)

    def state_list(self, e: Expr | None, f: SourceFile) -> list[str] | None:
        e = self.unwrap(e) if e is not None else e
        if isinstance(e, Call) and not e.args and dotted(e.func) in ("set", "frozenset", "tuple", "list"):
            return []
        if not isinstance(e, Seq):
            return None
        out = [self.state(x, f) for x in e.items]
        return None if None in out else out

    # ------------------------------------------------------------ what was found
    def add(self, key: str, statement: str, definition: Rule, f: SourceFile, line: int, *, symbol: str | None = None,
            end: int | None = None, confidence: Confidence = Confidence.MEDIUM) -> None:
        if len(key) > 280:
            key = f"{key[:260]}~{hashlib.sha256(key.encode()).hexdigest()[:12]}"
        old = self.found.get(key)
        if old is not None:
            if old.definition == definition:
                return
            # Two classes or functions with one name that say different things. Both stay, so that the difference can be seen.
            key = f"{key}@{f.path}"[:290]
            if key in self.found:
                return
        if len(self.found) >= MAX_RULES:
            self.repo.note(f"Only the first {MAX_RULES} business rules are included.")
            return
        self.found[key] = SourceRule(key=key, statement=statement, definition=definition, confidence=confidence, ref=SourceRef(
            path=f.path, line_start=line, line_end=end or line, symbol=symbol, excerpt=f.lines(line, end or line, 600)))

    def limit(self, b: Bounds, *, max_expression: str | None = None) -> None:
        if not b.entity or not b.field or (TECHNICAL.match(field_name(b.field)) and not max_expression):
            return
        low = high = None
        for op, v in b.items:
            if b.integer and v.is_integer() and op in (">", "<"):
                op, v = (">=", v + 1) if op == ">" else ("<=", v - 1)
            if op in (">", ">=") and (low is None or (v, op == ">") > low):
                low = (v, op == ">")
            if op in ("<", "<=") and (high is None or (v, op != "<") < (high[0], not high[1])):
                high = (v, op == "<")
        if low and b.of == "length" and low[0] <= 0:
            low = None
        key = f"limit:{b.entity}.{field_name(b.field)}" + (".length" if b.of == "length" else "")
        what = f"{label(b.entity)} {label(b.field)}".capitalize()
        verb = "must have a length of" if b.of == "length" else "must be"

        def emit(part: str, lo, hi, exclusive: bool) -> None:
            says = [f"{'more than' if exclusive else 'at least'} {plain(lo[0])}"] if lo else []
            says += [f"{'less than' if exclusive else 'at most'} {plain(hi[0])}"] if hi else []
            self.add(f"{key}{part}:{b.origin}", f"{what} {verb} {' and '.join(says)}.", LimitRule(
                entity=b.entity, field=b.field, minimum=lo[0] if lo else None, maximum=hi[0] if hi else None, exclusive=exclusive, of=b.of),
                b.file, b.line, symbol=b.symbol, confidence=b.confidence)

        if max_expression:
            strict = any(op == "<" for op, _ in b.items)
            self.add(f"{key}.relative:{b.origin}", f"{what} must be {'less than' if strict else 'at most'} {max_expression}.",
                     LimitRule(entity=b.entity, field=b.field, max_expression=max_expression, exclusive=strict),
                     b.file, b.line, symbol=b.symbol, confidence=b.confidence)
        elif low and high and low[1] != high[1]:  # one definition has one `exclusive` for both ends
            emit(".min", low, None, low[1])
            emit(".max", None, high, high[1])
        elif low or high:
            emit("", low, high, (low or high)[1])

    def required(self, entity: str, name: str, origin: str, f: SourceFile, line: int, *, symbol=None, confidence=Confidence.HIGH) -> None:
        if entity and name:
            self.add(f"required:{entity}.{field_name(name)}:{origin}", f"{label(entity)} {label(name)} is required.".capitalize(),
                     RequiredRule(entity=entity, field=name), f, line, symbol=symbol, confidence=confidence)

    def unique(self, entity: str, names: list[str], f: SourceFile, line: int, *, symbol=None, confidence=Confidence.HIGH) -> None:
        names = sorted(dict.fromkeys(names))
        if entity and names and all(names) and names != ["id"]:
            what = f"Two {label(entity)} records cannot have the same {' and '.join(map(label, names))}."
            self.add(f"unique:{entity}.{'+'.join(map(field_name, names))}", what, UniqueRule(entity=entity, fields=names), f, line,
                     symbol=symbol, confidence=confidence)

    def status(self, entity: str, name: str, values: list[str], initial: str | None, f: SourceFile, line: int, *, symbol=None,
               persisted=False) -> None:
        values = list(dict.fromkeys(values))
        if entity and is_status(name) and len(values) >= 2 and not all(re.fullmatch("[A-Z]{2,3}", v) for v in values):  # CA, NY
            self.raw_fields.setdefault((entity, field_name(name)), name)
            self.states.setdefault((entity, field_name(name)), []).append(
                States(values, [initial] if initial in values else [], f, line, symbol, persisted))

    def ownership(self, entity: str, owner: str, routes: list[str], f: SourceFile, line: int, *, privileged: bool, symbol=None) -> None:
        text_ = f"Only the owner of {article(label(entity))} may use it" + (", apart from privileged roles." if privileged else ".")
        self.add(f"ownership:{entity}.{field_name(owner)}", text_, OwnershipRule(entity=entity, owner_field=owner, routes=sorted(set(routes))),
                 f, line, symbol=symbol)

    def permission(self, r: RouteInfo, roles: list[str], confidence: Confidence, f: SourceFile) -> None:
        if not r.method or not roles:
            return
        operation = f"{r.method} {r.path}"
        self.add(f"permission:{r.method} {re.sub(r'{[^}]*}', '{}', r.path)}", f"Only {' or '.join(roles)} may call {operation}.",
                 PermissionRule(operation=operation, roles=roles), f, r.ref.line_start, symbol=r.ref.symbol, confidence=confidence)

    def formula(self, entity: str, name: str, right: str, f: SourceFile, line: int, *, symbol=None) -> None:
        self.add(f"formula:{entity}.{field_name(name)}", f"{label(entity)} {label(name)} equals {right}.".capitalize(),
                 FormulaRule(entity=entity, expression=f"{name} == {right}"), f, line, symbol=symbol)

    def transitions(self, key: str, rule: TransitionRule, f: SourceFile, line: int, *, symbol=None, confidence=Confidence.MEDIUM) -> None:
        what = f"{label(rule.entity)} {label(rule.field)}".capitalize()
        if rule.allowed:
            pairs = dict.fromkeys(f"{c.source} to {c.to}" for c in rule.allowed)
            says = f"{what} changes only from {listed(pairs)}." if rule.complete else f"{what} can change from {listed(pairs)}."
        else:
            says = f"{what} is one of {listed(rule.states)}."
        self.add(key, says[:2000], rule, f, line, symbol=symbol, confidence=confidence)


def article(name: str) -> str:
    return f"{'an' if name[:1] in 'aeio' else 'a'} {name}"


def py_name(n: ast.AST) -> str:
    """The last part of a dotted name."""
    n = n.func if isinstance(n, ast.Call) else n.value if isinstance(n, ast.Subscript) else n
    return n.attr if isinstance(n, ast.Attribute) else n.id if isinstance(n, ast.Name) else ""


def literal_values(n: ast.AST | None) -> list[str]:
    """Literal["a", "b"], also when it may be None."""
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
        return literal_values(n.left) or literal_values(n.right)
    if not isinstance(n, ast.Subscript):
        return []
    if py_name(n) == "Optional":
        return literal_values(n.slice)
    if py_name(n) != "Literal":
        return []
    items = n.slice.elts if isinstance(n.slice, ast.Tuple) else [n.slice]
    values = [x.value for x in items if isinstance(x, ast.Constant) and isinstance(x.value, str)]
    return values if len(values) == len(items) else []
