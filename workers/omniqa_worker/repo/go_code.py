"""net/http, Gin, Echo and Chi routes, GORM models and `go test` tests.

Routers are followed as values: through variables, groups, struct fields and one function into another. A router whose
origin is not found keeps the path that is visible, and the limit is disclosed.
"""

import re
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ModelInfo, TestInfo

from .extractor import VERBS, Extractor, descend, guard, literal, named, unique
from .index import SourceFile, node_text
from .python_code import clean_path

_PACKAGES = {"github.com/gin-gonic/gin": "Gin", "github.com/labstack/echo": "Echo", "github.com/go-chi/chi": "Chi",
             "net/http": "net/http"}
_NEW = {"Gin": {"Default", "New"}, "Echo": {"New"}, "Chi": {"NewRouter", "NewMux"}, "net/http": {"NewServeMux"}}
_ROUTER_TYPES = {"Gin": {"Engine", "RouterGroup", "IRouter", "IRoutes"}, "Echo": {"Echo", "Group"}, "Chi": {"Router", "Mux"},
                 "net/http": {"ServeMux"}}
_DENIED = re.compile(r"Status(Unauthorized|Forbidden)\b|\b(401|403)\b")
_FUNCTIONS = ("function_declaration", "method_declaration")


@dataclass(eq=False)
class Router:
    framework: str
    known: bool = True
    guards: list[str] = field(default_factory=list)
    mounts: list[tuple["Router", str, list[str]]] = field(default_factory=list)
    where: str = ""


@dataclass
class Found:
    router: Router
    method: str | None
    path: str
    guards: list[str]
    handler: str | None
    file: SourceFile
    node: object


def params(path: str) -> str:
    """:id and *path become {id} and {path}; {path...} and {$} are net/http's own forms."""
    path = path.replace("{$}", "")
    return re.sub(r"(?<=/)[:*](\w+)", r"{\1}", re.sub(r"\{(\w+)\.\.\.\}", r"{\1}", path))


def folder(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


class GoCode(Extractor):
    languages = ("go",)

    def run(self) -> None:
        self.packages = {f.path: self._packages(f) for f in self.files}
        self.functions: dict[str, list[tuple[SourceFile, object]]] = {}
        self.fields: dict[tuple[str, str], Router] = {}  # (folder, struct field) -> router
        for f in self.files:
            for n in descend(f.tree.root_node, *_FUNCTIONS):
                self.functions.setdefault(node_text(n.child_by_field_name("name")), []).append((f, n))
            for d in descend(f.tree.root_node, "field_declaration"):
                if framework := self._router_type(f, d.child_by_field_name("type")):
                    for name in named(d, "field_identifier"):
                        self.fields[folder(f.path), node_text(name)] = Router(framework)
        self._routes()
        self._models()
        for f in self.files:
            if f.path.endswith("_test.go"):
                self._tests(f)
            elif self.uses(f, "github.com/gorilla/mux", "github.com/gofiber/fiber"):
                self.repo.note(f"{f.path}: routes of Gorilla mux and Fiber are not extracted.")

    def _packages(self, f: SourceFile) -> dict[str, str]:
        """Local package name -> import path."""
        out = {}
        for s in descend(f.tree.root_node, "import_spec"):
            path = literal(s.child_by_field_name("path")) or ""
            parts = [p for p in path.split("/") if not re.fullmatch(r"v\d+", p)]
            out[node_text(s.child_by_field_name("name")) or (parts[-1] if parts else "")] = path
        return out

    def _framework(self, f: SourceFile, package: str) -> str | None:
        path = self.packages[f.path].get(package, "")
        return next((name for prefix, name in _PACKAGES.items() if path == prefix or path.startswith(prefix + "/v")), None)

    def _router_type(self, f: SourceFile, node) -> str | None:
        m = re.fullmatch(r"\*?(\w+)\.(\w+)", node_text(node))
        framework = self._framework(f, m[1]) if m else None
        return framework if framework and m[2] in _ROUTER_TYPES[framework] else None

    # ---------------------------------------------------------------- finding functions
    def _candidates(self, f: SourceFile, node, env: dict) -> list[tuple[SourceFile, object]]:
        """Functions that `name`, `pkg.Name` or `value.Name` can mean. More than one = not certain."""
        if node.type == "identifier":
            return [(g, n) for g, n in self.functions.get(node_text(node), ())
                    if folder(g.path) == folder(f.path) and n.type == "function_declaration"]
        if node.type != "selector_expression":
            return []
        owner, name = node_text(node.child_by_field_name("operand")), node_text(node.child_by_field_name("field"))
        hits = self.functions.get(name, [])
        if owner in self.packages[f.path]:
            path = self.packages[f.path][owner]
            return [(g, n) for g, n in hits if n.type == "function_declaration" and folder(g.path)
                    and (path == folder(g.path) or path.endswith("/" + folder(g.path)))]
        hits = [(g, n) for g, n in hits if n.type == "method_declaration"]
        kind = env.get("type:" + owner.split(".")[-1])  # (folder, type name or "")
        if kind and len(hits) > 1:
            hits = [(g, n) for g, n in hits if folder(g.path) == kind[0] and kind[1] in ("", self._receiver(n)[1])]
        return hits

    @staticmethod
    def _receiver(n) -> tuple[str, str]:
        names = re.findall(r"\w+", re.sub(r"\[.*?\]", "", node_text(n.child_by_field_name("receiver"))))
        return (names[0], names[-1]) if len(names) > 1 else ("", names[0] if names else "")

    def _type_of(self, f: SourceFile, node) -> tuple[str, str] | None:
        """Where the type of `pkg.NewX()`, `NewX()`, `&pkg.X{}` or a declared type lives."""
        text = node_text(node)
        m = re.match(r"[&*]?(?:(\w+)\.)?(\w+)\s*([({]|$)", text)
        if not m:
            return None
        where = folder(f.path)
        if m[1]:
            path = self.packages[f.path].get(m[1])
            where = next((folder(g.path) for g in self.files if path and folder(g.path)
                          and (path == folder(g.path) or path.endswith("/" + folder(g.path)))), None)
            if where is None:
                return None
        if m[3] == "(":
            made = [n for g, n in self.functions.get(m[2], ()) if folder(g.path) == where]
            result = re.search(r"(\w+)", node_text(made[0].child_by_field_name("result"))) if len(made) == 1 else None
            return where, result[1] if result else ""
        return where, m[2]

    def _function_id(self, f: SourceFile, n) -> str | None:
        name = node_text(n.child_by_field_name("name"))
        return self.symbol_id(f, n, f"{self._receiver(n)[1]}.{name}" if n.type == "method_declaration" else name)

    # ---------------------------------------------------------------- constants
    def _text(self, f: SourceFile, node, depth: int = 0) -> str | None:
        if node is None or depth > 5:
            return None
        if (value := literal(node)) is not None:
            return value
        if node.type == "binary_expression" and any(c.type == "+" for c in node.children):
            parts = [self._text(f, node.child_by_field_name(s), depth + 1) for s in ("left", "right")]
            return "".join(parts) if None not in parts else None
        name, files = node_text(node), [g for g in self.files if folder(g.path) == folder(f.path)]
        if node.type == "selector_expression":
            path = self.packages[f.path].get(node_text(node.child_by_field_name("operand")), "")
            name = node_text(node.child_by_field_name("field"))
            files = [g for g in self.files if folder(g.path) and path.endswith("/" + folder(g.path))]
            if re.fullmatch(r"Method\w+", name) and path == "net/http":
                return name[6:].upper()
        elif node.type != "identifier":
            return None
        for g in files:
            for s in descend(g.tree.root_node, "const_spec"):
                if name in [node_text(x) for x in s.children_by_field_name("name")]:
                    value = s.child_by_field_name("value")
                    return self._text(g, value.named_children[0], depth + 1) if value is not None and value.named_child_count == 1 else None
        return None

    # ---------------------------------------------------------------- routes
    def _routes(self) -> None:
        self.consumed: set[int] = set()
        self.found: list[Found] = []
        waiting, by_entry = [], []
        for functions in self.functions.values():
            for f, n in functions:
                if f.path.endswith("_test.go"):
                    continue
                if any(self._router_type(f, p.child_by_field_name("type")) for p in self._parameters(n)):
                    waiting.append((f, n))
                    continue
                self.found = []
                self._evaluate(f, n, {}, ())
                by_entry.append((n.id, self.found))
        kept = [r for id_, found in by_entry if id_ not in self.consumed for r in found]
        for f, n in waiting:
            if n.id in self.consumed:
                continue
            self.found = []
            name = node_text(n.child_by_field_name("name"))
            self._evaluate(f, n, {}, (), unknown=f"{f.path}: no call of {name}() with a known router was found")
            kept += self.found
        for r in kept:
            # Echo applies Use() to every route; the others only to routes that are registered after it.
            own = [*r.router.guards, *r.guards] if r.router.framework == "Echo" else r.guards
            for prefix, outer in self._where(r.router):
                self.add_route(r.file, r.node, r.method, clean_path(prefix, params(r.path)), framework=r.router.framework,
                               handler=r.handler, auth=[*outer, *own])

    def _where(self, r: Router, seen: tuple = ()) -> list[tuple[str, list[str]]]:
        if r in seen:
            return []
        if not r.mounts:
            if not r.known:
                self.repo.note(f"{r.where}, so a prefix or an access check may be missing from its routes.")
            return [("", [])]
        out = []
        for parent, prefix, guards in r.mounts:
            late = parent.guards if parent.framework == "Echo" else []
            out += [(clean_path(p, prefix), unique([*g, *late, *guards])) for p, g in self._where(parent, (*seen, r))]
        return out

    @staticmethod
    def _parameters(n) -> list:
        return named(n.child_by_field_name("parameters"), "parameter_declaration")

    def _evaluate(self, f: SourceFile, n, bound: dict, stack: tuple, unknown: str = "") -> Router | None:
        """Walks one function. Returns the router it returns, if any."""
        if n.id in stack or len(stack) > 8:
            return None
        env = dict(bound)
        for p in [*self._parameters(n), *named(n.child_by_field_name("receiver"), "parameter_declaration")]:
            kind = p.child_by_field_name("type")
            for name in p.children_by_field_name("name"):
                framework = self._router_type(f, kind)
                if framework and node_text(name) not in env:
                    env[node_text(name)] = Router(framework, known=False, where=unknown or f"{f.path}: a router comes from outside")
                elif found := self._type_of(f, kind):
                    env.setdefault("type:" + node_text(name), found)
        return self._block(f, n.child_by_field_name("body"), env, (*stack, n.id))

    def _block(self, f: SourceFile, body, env: dict, stack: tuple) -> Router | None:
        result = None
        for s in body.named_children if body is not None else ():
            if s.type in ("short_var_declaration", "assignment_statement", "var_spec"):
                left = s.child_by_field_name("left")
                targets = left.named_children if left is not None else s.children_by_field_name("name")
                right = s.child_by_field_name("right") or s.child_by_field_name("value")
                values = right.named_children if right is not None else []
                for i, v in enumerate(values):
                    router = self._router(f, v, env, stack)
                    if i >= len(targets):
                        continue
                    name = node_text(targets[i])
                    shared = self.fields.get((folder(f.path), name.rsplit(".", 1)[-1])) if "." in name else None
                    if router and shared and router is not shared:
                        if not any(m[0] is router for m in shared.mounts):
                            shared.mounts.append((router, "", []))
                    elif router:
                        env[name] = router
                    elif found := self._type_of(f, v):
                        env["type:" + name] = found
                    if router is None:
                        self._calls(f, v, env, stack)
            elif s.type == "return_statement":
                for v in descend(s, "expression_list")[:1]:
                    for e in v.named_children:
                        result = self._router(f, e, env, stack) or result
            elif s.type == "func_literal":
                continue
            elif s.type == "call_expression":
                self._router(f, s, env, stack)
            else:
                result = self._block(f, s, env, stack) or result
        return result

    def _calls(self, f: SourceFile, node, env: dict, stack: tuple) -> None:
        """Struct literals such as &Server{router: r} and calls nested in an expression that is not a router itself."""
        for e in descend(node, "keyed_element"):
            key, value = e.named_children[0], e.named_children[-1]
            shared = self.fields.get((folder(f.path), node_text(key)))
            router = self._router(f, value.named_children[0] if value.type == "literal_element" else value, env, stack) if shared else None
            if router and router is not shared and not any(m[0] is router for m in shared.mounts):
                shared.mounts.append((router, "", []))

    def _router(self, f: SourceFile, node, env: dict, stack: tuple) -> Router | None:
        """The router an expression stands for. Registers routes on the way."""
        if node.type in ("unary_expression", "parenthesized_expression"):
            return self._router(f, node.named_children[0], env, stack)
        if node.type == "identifier":
            return env.get(node_text(node))
        if node.type == "selector_expression":
            return env.get(node_text(node)) or self.fields.get((folder(f.path), node_text(node.child_by_field_name("field"))))
        if node.type != "call_expression":
            return None
        fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments").named_children
        args = [a for a in args if a.type != "comment"]
        if fn.type == "selector_expression":
            owner, name = fn.child_by_field_name("operand"), node_text(fn.child_by_field_name("field"))
            package = self._framework(f, node_text(owner)) if owner.type == "identifier" and node_text(owner) not in env else None
            if package and name in _NEW[package]:
                return Router(package)
            if package == "net/http" and name in ("Handle", "HandleFunc"):
                default = env.setdefault("http.DefaultServeMux", Router("net/http"))
                return self._register(f, node, default, name, args, env, stack)
            router = None if package else self._router(f, owner, env, stack)
            if router:
                return self._register(f, node, router, name, args, env, stack)
        targets = self._candidates(f, fn, env)
        routers = [self._router(f, a, env, stack) if a.type != "func_literal" else None for a in args]
        if len(targets) == 1:
            g, target = targets[0]
            names = [node_text(x) for p in self._parameters(target) for x in p.children_by_field_name("name")]
            bound = {names[i]: r for i, r in enumerate(routers) if r and i < len(names)}
            self.consumed.add(target.id)
            before = len(self.found)
            made = self._evaluate(g, target, bound, stack)
            if not bound and made is None:  # an ordinary call: that function is looked at on its own
                self.consumed.discard(target.id)
                del self.found[before:]
            return made
        return None

    def _register(self, f: SourceFile, node, r: Router, name: str, args: list, env: dict, stack: tuple) -> Router | None:
        fw = r.framework
        if name in ("Use", "Pre"):
            r.guards += [g for a in args if (g := self._guard(a))]
            return r
        if name == "With":
            return Router(fw, mounts=[(r, "", [*r.guards, *(g for a in args if (g := self._guard(a)))])])
        if name in ("Group", "Route"):
            inner = next((a for a in args if a.type == "func_literal"), None)
            path = self._text(f, args[0]) if args and args[0] is not inner else ""
            if path is None:
                self.limit(f, node, "a route prefix is computed at run time.")
                return Router(fw, known=False, where=f"{f.path}:{node.start_point[0] + 1}: the prefix of a group is not known")
            child = Router(fw, mounts=[(r, params(path), [*r.guards, *(g for a in args[1:] if (g := self._guard(a)))])])
            if inner is not None:
                names = [node_text(x) for p in self._parameters(inner) for x in p.children_by_field_name("name")]
                self._block(f, inner.child_by_field_name("body"), {**env, **({names[0]: child} if names else {})}, stack)
            return child
        method: str | None = None
        if name == "Mount" and len(args) > 1:
            sub, path = self._router(f, args[1], env, stack), self._text(f, args[0])
            if sub and path is not None:
                sub.mounts.append((r, params(path), list(r.guards)))
            elif sub or path is None:
                self.limit(f, node, "a mounted router could not be resolved.")
            return None
        if name.upper() in VERBS and (name.isupper() if fw != "Chi" else name.istitle()):
            method, rest = name.upper(), args
        elif name in ("Any", "Handle", "HandleFunc") and not (fw == "Gin" and name == "Handle"):
            rest = args
        elif name in ("Handle", "Add", "Method", "MethodFunc") and args:
            method, rest = self._text(f, args[0]), args[1:]
            if method is None:
                self.limit(f, node, "the method of a route is computed at run time.")
                return None
        else:
            return None
        if len(rest) < 2:
            return None
        path = self._text(f, rest[0])
        if path is None:
            self.limit(f, node, "a route path is computed at run time.")
            return None
        if fw == "net/http":
            m = re.match(r"(?:([A-Z]+)\s+)?([^/\s]*)(/.*)$", path)
            if not m:
                return None
            method, path = m[1], m[3]
            strip = re.match(r"http\.StripPrefix$", node_text(rest[1].child_by_field_name("function"))) if rest[1].type == "call_expression" else None
            inner = rest[1].child_by_field_name("arguments").named_children if strip else []
            sub = self._router(f, inner[1] if len(inner) == 2 else rest[1], env, stack)
            if sub and sub is not r:
                sub.mounts.append((r, (self._text(f, inner[0]) or "") if len(inner) == 2 else "", []))
                return None
        handler = rest[1] if fw == "Echo" else rest[-1]
        middleware = [a for a in rest[1:] if a is not handler]
        target, wrapped = self._handler(f, handler, env)
        self.found.append(Found(r, method, path, [*r.guards, *unique([*(self._guard(a) for a in middleware), *wrapped])],
                                target, f, node))
        return r

    @staticmethod
    def _guard(node) -> str | None:
        call = node.type == "call_expression"
        name = node_text(node.child_by_field_name("function") if call else node)
        if node.type == "func_literal" or not re.fullmatch(r"[\w.]+", name) or not guard(name):
            return None
        args = [a for x in node.child_by_field_name("arguments").named_children if (a := literal(x))] if call else []
        return f"{name}({', '.join(args)})" if args else name

    def _handler(self, f: SourceFile, node, env: dict) -> tuple[str | None, list[str]]:
        """(symbol id, access checks around or inside the handler)"""
        guards = []
        for _ in range(6):
            if node.type != "call_expression":
                break
            fn, args = node.child_by_field_name("function"), node.child_by_field_name("arguments").named_children
            if g := self._guard(node):
                guards.append(g)
            inner = [a for a in args if a.type in ("identifier", "selector_expression", "func_literal", "call_expression")]
            if not inner or (len(self._candidates(f, fn, env)) == 1 and not g and not re.search(r"HandlerFunc$", node_text(fn))):
                node = fn
                break
            node = inner[-1]
        if node.type == "func_literal":
            return None, guards + self._denies(node)
        hits = self._candidates(f, node, env)
        if len(hits) != 1:
            return None, guards
        return self._function_id(*hits[0]), guards + self._denies(hits[0][1])

    @staticmethod
    def _denies(node) -> list[str]:
        for i in descend(node, "if_statement"):
            if m := _DENIED.search(node_text(i)):
                return ["inline:" + (m[2] or {"Unauthorized": "401", "Forbidden": "403"}[m[1]])]
        return []

    # ---------------------------------------------------------------- GORM
    def _models(self) -> None:
        structs = {}
        for f in self.files:
            if f.path.endswith("_test.go"):
                continue
            for s in descend(f.tree.root_node, "type_spec"):
                body = s.child_by_field_name("type")
                if body is not None and body.type == "struct_type":
                    structs[node_text(s.child_by_field_name("name")), folder(f.path)] = (f, s, descend(body, "field_declaration"))
        tables = {}
        for f, n in self.functions.get("TableName", ()):
            values = [literal(x) for r in descend(n, "return_statement") for x in descend(r, "interpreted_string_literal")]
            if n.type == "method_declaration":
                tables[self._receiver(n)[1], folder(f.path)] = values[0] if len(values) == 1 else None
        for key, (f, s, declared) in structs.items():
            tags = [node_text(d.child_by_field_name("tag")) for d in declared]
            embedded = any(node_text(d.child_by_field_name("type")) == "gorm.Model" for d in declared)
            if not (embedded or key in tables or any('gorm:"' in t for t in tags)):
                continue
            fields, relations = [], []
            if embedded:
                fields = [{"name": "ID", "type": "uint", "primary_key": True}, {"name": "CreatedAt", "type": "time.Time"},
                          {"name": "UpdatedAt", "type": "time.Time"}, {"name": "DeletedAt", "type": "gorm.DeletedAt", "nullable": True}]
            for d, tag in zip(declared, tags, strict=True):
                m = re.search(r'gorm:"([^"]*)"', tag)
                options = {}
                for part in m[1].split(";") if m else ():
                    k, _, v = part.partition(":")
                    options[re.sub(r"[ _]", "", k).lower()] = v
                if "-" in options:
                    continue
                kind = node_text(d.child_by_field_name("type"))
                target = re.sub(r"^[\[\]*]+", "", kind)
                for name in named(d, "field_identifier"):
                    if (target, key[1]) in structs or "foreignkey" in options or "many2many" in options:
                        relations.append(target.rsplit(".", 1)[-1])
                        continue
                    info = {"name": options.get("column") or node_text(name), "type": kind,
                            "nullable": not options.keys() & {"notnull", "primarykey"}}
                    if "primarykey" in options or node_text(name) == "ID":
                        info["primary_key"] = True
                    if options.keys() & {"unique", "uniqueindex"}:
                        info["unique"] = True
                    if options.get("size", "").isdigit():
                        info["max_length"] = int(options["size"])
                    fields.append(info)
            self.models.append(ModelInfo(name=key[0], table=tables.get(key), fields=fields, relationships=sorted(set(relations)),
                                         ref=self.ref(f, s, key[0])))

    # ---------------------------------------------------------------- tests
    def _tests(self, f: SourceFile) -> None:
        for n in named(f.tree.root_node, "function_declaration"):
            name = node_text(n.child_by_field_name("name"))
            if not re.match(r"Test($|[^a-z])", name) or "testing.T" not in node_text(n.child_by_field_name("parameters")):
                continue
            covers = []
            for c in descend(n, "call_expression"):
                fn, args = c.child_by_field_name("function"), c.child_by_field_name("arguments").named_children
                call = node_text(fn)
                texts = [self._text(f, a) for a in args[:3]]
                if call in ("httptest.NewRequest", "http.NewRequest") and len(texts) > 1 and texts[1] and texts[1].startswith("/"):
                    covers.append(f"{(texts[0] or 'GET').upper()} {texts[1].split('?')[0]}")
                elif m := re.search(r"\.(Get|Post|Head)$", call):
                    path = next((t for a in args[:1] for x in [a, *a.named_children] if (t := literal(x)) and t.startswith("/")), None)
                    if path:
                        covers.append(f"{m[1].upper()} {path.split('?')[0]}")
                elif len(hits := self._candidates(f, fn, {})) == 1 and not hits[0][0].path.endswith("_test.go"):
                    covers.append(self._function_id(*hits[0]))
            kind = "integration" if self.uses(f, "net/http/httptest") else "unit"
            self.tests.append(TestInfo(name=name, kind=kind, ref=self.ref(f, n, name), covers=sorted(unique(covers))))
