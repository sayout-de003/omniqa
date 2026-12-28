"""Axum and Actix Web routes, Diesel and SeaORM models, and Rust tests."""

import re
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ModelInfo, TestInfo

from .extractor import IDENTITY, VERBS, Extractor, descend, guard, inside, literal, named, unique
from .index import SourceFile, node_text
from .python_code import clean_path
from .schemas_code import _balanced, _ref, _split

_VERB = {v.lower(): v for v in VERBS} | {"any": None, "trace": "TRACE"}
_DENIED = re.compile(r"\b(UNAUTHORIZED|FORBIDDEN|Unauthorized|Forbidden)\b")
# Extractors that read the request or shared state. Their type argument says nothing about access.
_PLAIN = re.compile(r"^&?(mut )?([\w:]+::)?(State|Json|Form|Query|Path|Data|Option|Bytes|String|HeaderMap|Multipart)\b")
_FUNCTION = "function_item"


@dataclass
class Item:
    method: str | None
    path: str
    handler: str | None
    guards: list[str]
    file: SourceFile
    node: object
    framework: str


@dataclass(eq=False)
class Value:
    """A Router, App, scope, resource or ServiceConfig."""

    framework: str
    prefix: str = ""
    items: list[Item] = field(default_factory=list)
    guards: list[str] = field(default_factory=list)  # of the whole scope, whatever the order of the calls
    used: bool = False

    def flat(self) -> list[Item]:
        self.used = True
        return [Item(i.method, clean_path(self.prefix, i.path), i.handler, unique([*self.guards, *i.guards]), i.file, i.node, i.framework)
                for i in self.items]


def attributes(node) -> list[str]:
    """The text of the #[...] lines above an item, nearest last."""
    out, n = [], node.prev_named_sibling
    while n is not None and n.type in ("attribute_item", "line_comment", "block_comment"):
        if n.type == "attribute_item":
            out.append(node_text(n)[2:-1].strip())
        n = n.prev_named_sibling
    return out[::-1]


def params(path: str) -> str:
    """:id, *rest, {*rest} and {tail:.*} become {name}."""
    return re.sub(r"\{\*(\w+)\}", r"{\1}", re.sub(r"(?<=/)[:*](\w+)", r"{\1}", path))


def last(node) -> str:
    return re.sub(r"::<.*?>$", "", re.sub(r"\s", "", node_text(node))).rsplit("::", 1)[-1]


class RustCode(Extractor):
    languages = ("rust",)

    def run(self) -> None:
        self.functions: dict[str, list[tuple[SourceFile, object]]] = {}
        for f in self.files:
            for n in descend(f.tree.root_node, _FUNCTION):
                self.functions.setdefault(node_text(n.child_by_field_name("name")), []).append((f, n))
            if re.search(r"\brocket::|\bwarp::Filter|\bpoem::", f.text):
                self.repo.note(f"{f.path}: routes of Rocket, Warp and Poem are not extracted.")
        self._routes()
        for f in self.files:
            self._diesel(f)
            self._sea_orm(f)
            self._tests(f)

    # ---------------------------------------------------------------- names
    @staticmethod
    def _module(path: str) -> str:
        parts = path.removesuffix(".rs").split("/")
        return parts[-2] if parts[-1] in ("mod", "lib", "main") and len(parts) > 1 else parts[-1]

    def _function(self, f: SourceFile, node) -> tuple[SourceFile, object] | None:
        """The function that a name or path such as users::routes means, when only one is possible."""
        if node is None or node.type not in ("identifier", "scoped_identifier", "generic_function"):
            return None
        parts = re.sub(r"::<.*>$", "", re.sub(r"\s", "", node_text(node))).split("::")
        hits = self.functions.get(parts[-1], [])
        if len(parts) > 1:
            owner = parts[-2]
            if owner == "Self":
                return next(((g, n) for g, n in hits if g is f), None)
            if owner not in ("self", "super", "crate"):
                hits = [(g, n) for g, n in hits if self._module(g.path) == owner or self._owner(n) == owner]
        else:
            local = [(g, n) for g, n in hits if g is f and not self._owner(n)]
            used = [m for m in f.modules if re.search(rf"\b{parts[-1]}\b", m)]
            hits = local or ([(g, n) for g, n in hits if any(re.search(rf"\b{self._module(g.path)}\b", m) for m in used)] or hits)
        return hits[0] if len(hits) == 1 else None

    @staticmethod
    def _owner(n) -> str:
        impl = inside(n, "impl_item", "mod_item")
        found = re.search(r"\w+", node_text(impl.child_by_field_name("type") or impl.child_by_field_name("name"))) if impl else None
        return found[0] if found else ""

    def _handler(self, f: SourceFile, node) -> tuple[str | None, list[str]]:
        """(symbol id, access checks in the handler's parameters and body)"""
        hit = self._function(f, node)
        if not hit:
            return None, self._denies(node) if node is not None and node.type == "closure_expression" else []
        g, n = hit
        return self.symbol_id(g, n, node_text(n.child_by_field_name("name"))), self._checks(n)

    def _checks(self, n) -> list[str]:
        out = []
        for p in named(n.child_by_field_name("parameters"), "parameter"):
            kind = node_text(p.child_by_field_name("type"))
            if not _PLAIN.match(kind) and (m := next((w for w in re.findall(r"\w+", kind) if IDENTITY.search(w)), None)):
                out.append(f"extractor:{m}")
        return out + self._denies(n)

    @staticmethod
    def _denies(n) -> list[str]:
        for i in descend(n, "if_expression", "match_expression", "let_declaration"):
            if m := _DENIED.search(node_text(i)):
                return ["inline:" + ("401" if m[1].lower() == "unauthorized" else "403")]
        return []

    @staticmethod
    def _guards(node) -> list[str]:
        """Names inside a middleware expression that point to an access check."""
        names = [last(x) for x in descend(node, "identifier", "scoped_identifier", "type_identifier")
                 if x.parent.type not in ("scoped_identifier", "field_expression", "reference_expression")]
        names += [node_text(x).split("::")[-2] for x in descend(node, "scoped_identifier") if "::" in node_text(x)]
        return unique(n for n in names if guard(n))[:1]

    # ---------------------------------------------------------------- routes
    def _routes(self) -> None:
        self.used_functions: set[int] = set()
        self.registered: set[int] = set()
        results, waiting = [], []
        for functions in self.functions.values():
            for f, n in functions:
                if any("test" in a.split("(")[0] for a in attributes(n)):
                    continue
                if re.search(r"\bServiceConfig\b|:\s*(axum::)?Router\b", node_text(n.child_by_field_name("parameters"))):
                    waiting.append((f, n))
                    continue
                self.values: list[Value] = []
                self._call(f, n, [], ())
                results.append((n.id, self.values))
        for f, n in waiting:
            if n.id not in self.used_functions:
                name = node_text(n.child_by_field_name("name"))
                self.repo.note(f"{f.path}: no call of {name}() was found, so a prefix or an access check may be missing from its routes.")
                self.values = [v := Value("Actix Web" if "ServiceConfig" in node_text(n) else "Axum")]
                self._call(f, n, [v], ())
                results.append((0, self.values))
        for id_, values in results:
            if id_ in self.used_functions:
                continue
            for i in (i for v in values if not v.used for i in v.flat()):
                self.add_route(i.file, i.node, i.method, params(i.path), framework=i.framework, handler=i.handler, auth=i.guards)
        for functions in self.functions.values():
            for f, n in functions:
                if n.id not in self.registered and (own := self._attributed(f, n)):
                    self.repo.note(f"{f.path}: handler {node_text(n.child_by_field_name('name'))}() is never registered, so its route may not be reachable.")
                    for i in own:
                        self.add_route(f, n, i.method, params(i.path), framework=i.framework, handler=i.handler, auth=i.guards)

    def _attributed(self, f: SourceFile, n) -> list[Item]:
        """#[get("/x")] and #[route("/x", method = "GET")] of Actix Web."""
        out = []
        if not re.search(r"\bactix_web\b", f.text):
            return out
        for a in attributes(n):
            m = re.match(r"(?:actix_web::|web::)?(get|post|put|patch|delete|head|options|route)\s*\(\s*r?#*\"([^\"]*)\"(.*)", a, re.S)
            if not m:
                continue
            methods = re.findall(r'method\s*=\s*"(\w+)"', m[3]) if m[1] == "route" else [m[1].upper()]
            wraps = [w for w in re.findall(r'wrap\s*=\s*"([^"]+)"', m[3]) if guard(w)]
            handler, checks = self.symbol_id(f, n, node_text(n.child_by_field_name("name"))), self._checks(n)
            out += [Item(x, m[2], handler, [*wraps, *checks], f, n, "Actix Web") for x in methods or [None]]
        return out

    def _call(self, f: SourceFile, n, args: list, stack: tuple) -> Value | None:
        if n.id in stack or len(stack) > 8:
            return None
        env = {}
        for p, v in zip(named(n.child_by_field_name("parameters"), "parameter"), args, strict=False):
            if v is not None:
                env[node_text(p.child_by_field_name("pattern")).removeprefix("mut ").strip()] = v
        return self._block(f, n.child_by_field_name("body"), env, (*stack, n.id))

    def _block(self, f: SourceFile, body, env: dict, stack: tuple) -> Value | None:
        """Walks statements in order. Returns the value of the last expression."""
        result = None
        for s in body.named_children if body is not None else ():
            result = None
            if s.type == "expression_statement":
                s = s.named_children[0] if s.named_children else s
            if s.type == "let_declaration":
                v = self._value(f, s.child_by_field_name("value"), env, stack)
                if v:
                    env[node_text(s.child_by_field_name("pattern")).removeprefix("mut ").strip()] = v
            elif s.type == "assignment_expression":
                v = self._value(f, s.child_by_field_name("right"), env, stack)
                if v:
                    env[node_text(s.child_by_field_name("left"))] = v
            elif s.type == "return_expression":
                return self._value(f, s.named_children[0], env, stack) if s.named_children else None
            elif s.type == _FUNCTION:
                continue
            else:
                result = self._value(f, s, env, stack)
        return result

    def _value(self, f: SourceFile, node, env: dict, stack: tuple) -> Value | None:
        if node is None:
            return None
        if node.type == "identifier":
            return env.get(node_text(node))
        if node.type == "block":
            return self._block(f, node, env, stack)
        if node.type == "call_expression":
            handled, v = self._expression(f, node, env, stack)
            if handled:
                return v
        elif node.type == _FUNCTION:
            return None
        found = None
        for c in node.named_children:  # closures, awaits, references, if and match arms
            v = self._value(f, c, env, stack)
            found = found or v
        return found if node.type in ("await_expression", "reference_expression", "try_expression", "parenthesized_expression",
                                      "if_expression", "closure_expression") else None

    def _new(self, framework: str, prefix: str = "") -> Value:
        v = Value(framework, prefix)
        self.values.append(v)
        return v

    def _expression(self, f: SourceFile, node, env: dict, stack: tuple) -> tuple[bool, Value | None]:
        fn, arguments = node.child_by_field_name("function"), node.child_by_field_name("arguments")
        args = [a for a in arguments.named_children if "comment" not in a.type]
        text = re.sub(r"\s|::<.*?>", "", node_text(fn))
        if fn.type != "field_expression":
            if re.fullmatch(r"(axum::)?Router::(new|default)", text):
                return True, self._new("Axum")
            if re.fullmatch(r"(actix_web::)?App::new", text):
                return True, self._new("Actix Web")
            if re.fullmatch(r"(actix_web::)?(web::)?(scope|resource)", text) and args and "actix_web" in f.text:
                path = literal(args[0])
                if path is None:
                    self.limit(f, node, "a route prefix is computed at run time.")
                return True, self._new("Actix Web", path or "")
            hit = self._function(f, fn)
            values = [self._value(f, a, env, stack) for a in args]
            if hit and (any(values) or re.search(r"\bRouter\b|\bScope\b|\bResource\b", node_text(hit[1].child_by_field_name("return_type")))):
                self.used_functions.add(hit[1].id)
                return True, self._call(*hit, values, stack)
            return True, None
        base, name = self._value(f, fn.child_by_field_name("value"), env, stack), node_text(fn.child_by_field_name("field"))
        if base is None:
            return False, None
        if name == "route" and len(args) == 2:
            path = literal(args[0])
            if path is None:
                self.limit(f, arguments, "a route path is computed at run time.")
                return True, base
            for method, handler, guards in self._methods(f, args[1]):
                target, checks = self._handler(f, handler)
                base.items.append(Item(method, path, target, [*guards, *checks], f, arguments, base.framework))
        elif name in ("route", "to") and len(args) == 1:  # on an Actix resource
            for method, handler, guards in self._methods(f, args[0]) if name == "route" else [(None, args[0], [])]:
                target, checks = self._handler(f, handler)
                base.items.append(Item(method, "", target, [*guards, *checks], f, arguments, base.framework))
        elif name in ("nest", "merge", "service") and args:
            sub = self._value(f, args[-1], env, stack)
            prefix = literal(args[0]) if name == "nest" else ""
            hit = self._function(f, args[-1]) if name == "service" and not sub else None
            if sub and sub is not base and prefix is not None:
                base.items += [Item(i.method, clean_path(prefix, i.path), i.handler, i.guards, i.file, i.node, i.framework) for i in sub.flat()]
            elif hit and (own := self._attributed(*hit)):
                self.registered.add(hit[1].id)
                base.items += own
            else:
                self.limit(f, arguments, "a nested router could not be resolved, so its routes or their prefix may be missing.")
        elif name in ("layer", "route_layer") and args:  # covers the routes added so far
            for i in base.items:
                i.guards = [*self._guards(args[0]), *i.guards]
        elif name == "wrap" and args:
            base.guards = [*self._guards(args[0]), *base.guards]
        elif name == "configure" and args:
            hit = self._function(f, args[0])
            if hit:
                self.used_functions.add(hit[1].id)
                self._call(*hit, [base], stack)
            elif args[0].type == "closure_expression":
                names = re.findall(r"\w+", node_text(args[0].child_by_field_name("parameters")))
                self._value(f, args[0].child_by_field_name("body"), {**env, **({names[0]: base} if names else {})}, stack)
            else:
                self.limit(f, arguments, "a configuration function could not be resolved.")
        return True, base

    def _methods(self, f: SourceFile, node) -> list[tuple[str | None, object, list[str]]]:
        """get(a).post(b) of Axum, web::get().to(a) of Actix: (method, handler, guards)."""
        if node.type != "call_expression":
            return []
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments").named_children
        name = last(fn) if fn.type != "field_expression" else node_text(fn.child_by_field_name("field"))
        if fn.type != "field_expression":
            if name in _VERB:
                return [(_VERB[name], args[0] if args else None, [])]
            if name in ("on", "method") and args and (m := re.search(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", node_text(args[0]))):
                return [(m[1], args[1] if len(args) > 1 else None, [])]
            return [(None, None, [])] if name == "route" else []
        before = self._methods(f, fn.child_by_field_name("value"))
        if name in _VERB and args:
            return [*before, (_VERB[name], args[0], [])]
        if name == "to" and before and args:
            return [(before[0][0], args[0], before[0][2])]
        if name in ("layer", "route_layer", "wrap") and args:
            return [(m, h, [*self._guards(args[0]), *g]) for m, h, g in before]
        return before

    # ---------------------------------------------------------------- models
    def _diesel(self, f: SourceFile) -> None:
        joins = re.findall(r"joinable!\s*\(\s*(\w+)\s*->\s*(\w+)\s*\(\s*(\w+)", f.text)
        for m in re.finditer(r"\btable!\s*\{", f.text):
            end = _balanced(f.text, m.end() - 1)
            body = re.sub(r"//[^\n]*|#\[[^\]]*\]", "", f.text[m.end():end])
            head = re.search(r"(?:\w+\.)?(\w+)\s*(?:\(([^)]*)\))?\s*\{", body)
            if not head:
                continue
            keys, table = set(re.findall(r"\w+", head[2] or "id")), head[1]
            fields = []
            for part in _split(body[head.end():body.rfind("}")]):
                if c := re.match(r"(\w+)\s*->\s*([\s\S]+)", part):
                    info = {"name": c[1], "type": re.sub(r"\s", "", c[2]), "nullable": "Nullable<" in c[2]}
                    if c[1] in keys:
                        info["primary_key"] = True
                    if fk := next((b for a, b, col in joins if a == table and col == c[1]), None):
                        info["foreign_key"] = fk
                    fields.append(info)
            self.models.append(ModelInfo(name=table, table=table, fields=fields, ref=_ref(f, m.start(), end, table),
                                         relationships=sorted({b for a, b, _ in joins if a == table} | {a for a, b, _ in joins if b == table})))

    def _sea_orm(self, f: SourceFile) -> None:
        for s in descend(f.tree.root_node, "struct_item"):
            marks = " ".join(attributes(s))
            if "DeriveEntityModel" not in marks:
                continue
            table = re.search(r'table_name\s*=\s*"([^"]+)"', marks)
            fields = []
            for d in named(s.child_by_field_name("body"), "field_declaration"):
                own, kind = " ".join(attributes(d)), node_text(d.child_by_field_name("type"))
                info = {"name": node_text(d.child_by_field_name("name")), "type": kind, "nullable": kind.startswith("Option<")}
                if c := re.search(r'column_name\s*=\s*"([^"]+)"', own):
                    info["name"] = c[1]
                if "primary_key" in own:
                    info["primary_key"] = True
                if re.search(r"\bunique\b", own):
                    info["unique"] = True
                fields.append(info)
            related = re.findall(r'(?:belongs_to|has_many|has_one)\s*=\s*"(?:super::|crate::)?(?:\w+::)*?(\w+)::Entity"', f.text)
            # Every SeaORM entity struct is called Model; the module is the name people use.
            name = self._module(f.path)
            self.models.append(ModelInfo(name=name, table=table[1] if table else None, fields=fields,
                                         relationships=sorted(set(related)), ref=self.ref(f, s, name)))

    # ---------------------------------------------------------------- tests
    def _tests(self, f: SourceFile) -> None:
        for n in descend(f.tree.root_node, _FUNCTION):
            if not any(re.match(r"([\w:]+::)?(test|rstest|test_case)\b(?!_)", a) for a in attributes(n)):
                continue
            name, covers = node_text(n.child_by_field_name("name")), []
            for c in descend(n, "call_expression"):
                fn, args = c.child_by_field_name("function"), c.child_by_field_name("arguments").named_children
                path = literal(args[0]) if args else None
                if path and path.startswith("/"):
                    call = last(fn) if fn.type != "field_expression" else node_text(fn.child_by_field_name("field"))
                    around = node_text(inside(c, "let_declaration", "expression_statement") or c)
                    m = re.search(r"method\(\s*\"?(?:[\w:]+::)?(GET|POST|PUT|PATCH|DELETE)|TestRequest::(get|post|put|patch|delete)\(", around)
                    verb = _VERB.get(call) or (m and (m[1] or m[2].upper())) or ("GET" if call == "uri" else "")
                    if call in _VERB or call == "uri":
                        covers.append(f"{verb} {path.split('?')[0]}".strip())
                elif (hit := self._function(f, fn)) and hit[1].id != n.id and not any("test" in a for a in attributes(hit[1])):
                    covers.append(self.symbol_id(*hit, node_text(hit[1].child_by_field_name("name"))))
            kind = "integration" if re.search(r"(^|/)tests/", f.path) or any(" " in c for c in covers) else "unit"
            self.tests.append(TestInfo(name=name, kind=kind, ref=self.ref(f, n, name), covers=sorted(unique(covers))))
