"""Routes, models, tests and issues in Python. Uses the standard `ast` module, which parses and never runs code."""

import ast
import re
import warnings
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ApiCall, ModelInfo, RouteInfo, SourceRef, StaticIssue, TestInfo
from omniqa_contracts.enums import Confidence, Severity

from .index import Repo, Resolver, SourceFile

HTTP = {"get", "post", "put", "patch", "delete", "head", "options"}
GUARD = re.compile(
    r"(?i)(auth(?!ors?(_|\b))|login|logged|permission|admin|staff|superuser|jwt|api_?key|require|principal|role|scope|"
    r"current_?(user|account|member)|(user|verify)_?(token|session)|is_?(owner|active))")
AUTH_PATH = re.compile(r"(?i)/(login|signin|sign-in|register|signup|sign-up|logout|token|password|forgot|reset|health|webhooks?|docs|openapi|oauth|callback)")


def dotted(n: ast.AST | None) -> str:
    if isinstance(n, ast.Name):
        return n.id
    if isinstance(n, ast.Attribute):
        base = dotted(n.value)
        return f"{base}.{n.attr}" if base else n.attr
    if isinstance(n, ast.Call):
        return dotted(n.func)
    return ""


def const(n: ast.AST | None) -> str | None:
    return n.value if isinstance(n, ast.Constant) and isinstance(n.value, str) else None


def kwarg(call: ast.Call, name: str) -> ast.AST | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def guard_label(n: ast.AST) -> str:
    """require('x') -> require(x)"""
    name = dotted(n)
    args = [a for a in (const(a) for a in n.args) if a] if isinstance(n, ast.Call) else []
    return f"{name}({', '.join(args)})" if args else name


def clean_path(*parts: str) -> str:
    path = "/" + "/".join(p.strip("/") for p in parts if p and p.strip("/"))
    path = re.sub(r"<(?:[^<>:]+:)?(\w+)>", r"{\1}", path)
    return re.sub(r"\{(\w+):[^}]*\}", r"{\1}", path)


@dataclass
class _Router:
    prefix: str = ""
    guards: list[str] = field(default_factory=list)
    is_app: bool = False
    framework: str = "FastAPI"


Key = tuple[str, str]  # (file, variable)


class PythonCode:
    def __init__(self, repo: Repo, resolver: Resolver):
        self.repo, self.resolver = repo, resolver
        self.trees: dict[str, ast.Module] = {}
        self.routes: list[RouteInfo] = []
        self.models: list[ModelInfo] = []
        self.tests: list[TestInfo] = []
        self.issues: list[StaticIssue] = []
        self.api_calls: list[ApiCall] = []
        for f in repo.of("python"):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    self.trees[f.path] = ast.parse(f.text)
            except (SyntaxError, ValueError, RecursionError, MemoryError):
                repo.note(f"{f.path} is not valid Python 3.12, so its routes and models were not extracted.")

    def run(self) -> None:
        self._routers()
        self._django()
        for path, tree in self.trees.items():
            f = self.repo.files[path]
            self._models(f, tree)
            if _is_test_file(path):
                self._tests(f, tree)
            else:
                self._issues(f, tree)

    def _ref(self, f: SourceFile, n: ast.AST, symbol: str | None = None) -> SourceRef:
        start = min([n.lineno, *(d.lineno for d in getattr(n, "decorator_list", []))])
        return SourceRef(path=f.path, line_start=start, line_end=n.end_lineno, symbol=symbol,
                         excerpt=f.lines(start, n.end_lineno, 4000))

    def _symbol_id(self, f: SourceFile, name: str) -> str | None:
        return next((s.id for s in f.symbols if s.id.split("::", 1)[1] == name), None)

    # ------------------------------------------------------------ FastAPI, Starlette-style, Flask
    def _routers(self) -> None:
        routers: dict[Key, _Router] = {}
        includes: list[tuple[Key, Key, str | None, list[str], bool]] = []
        found: list[tuple[Key, RouteInfo]] = []

        for path, tree in self.trees.items():
            for n in ast.walk(tree):
                if not (isinstance(n, ast.Assign | ast.AnnAssign) and isinstance(n.value, ast.Call)):
                    continue
                target = n.targets[0] if isinstance(n, ast.Assign) else n.target
                kind = dotted(n.value.func).split(".")[-1]
                if not isinstance(target, ast.Name) or kind not in ("FastAPI", "APIRouter", "Flask", "Blueprint"):
                    continue
                flask = kind in ("Flask", "Blueprint")
                routers[path, target.id] = _Router(
                    const(kwarg(n.value, "url_prefix" if flask else "prefix")) or "",
                    self._depends(kwarg(n.value, "dependencies")), kind in ("FastAPI", "Flask"),
                    "Flask" if flask else "FastAPI")

        def key_of(f: SourceFile, n: ast.AST) -> Key | None:
            name = dotted(n)
            if (f.path, name) in routers:
                return f.path, name
            head, _, rest = name.partition(".")
            hit = self.resolver.name(f, head)
            if hit:
                file, original = hit
                candidate = (file, rest or original or "")
                if candidate in routers:
                    return candidate
            return None

        for path, tree in self.trees.items():
            f = self.repo.files[path]
            aliases = self._guard_aliases(tree)
            for n in ast.walk(tree):
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                    if n.func.attr in ("include_router", "register_blueprint", "mount") and n.args:
                        parent = key_of(f, n.func.value)
                        child = key_of(f, n.args[1] if n.func.attr == "mount" and len(n.args) > 1 else n.args[0])
                        if child is None:
                            if n.func.attr != "mount":
                                self.repo.note(f"{path}:{n.lineno}: the included router could not be resolved.")
                            continue
                        if n.func.attr == "mount":
                            prefix = const(n.args[0])
                        else:
                            prefix = const(kwarg(n, "prefix") or kwarg(n, "url_prefix"))
                        # Inside a factory the app is often a parameter, so an unknown parent counts as an app.
                        includes.append((parent or (path, dotted(n.func.value)), child, prefix,
                                         self._depends(kwarg(n, "dependencies")),
                                         n.func.attr == "register_blueprint"))
                    elif n.func.attr == "add_url_rule" and n.args and (k := key_of(f, n.func.value)):
                        view = n.args[2] if len(n.args) > 2 else kwarg(n, "view_func")
                        for m in self._methods(n) or ["GET"]:
                            found.append((k, RouteInfo(kind="backend", method=m, path=const(n.args[0]) or "/",
                                                       handler=self._handler(f, view), ref=self._ref(f, n),
                                                       framework="Flask")))
                if not isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef):
                    continue
                guards = [g for d in n.decorator_list if (g := guard_label(d)) and GUARD.search(g)]
                guards += self._param_guards(n, aliases, f) + self._inline_guards(n)
                for d in n.decorator_list:
                    if isinstance(d, ast.Attribute) and d.attr in ("before_request", "before_app_request"):
                        k = key_of(f, d.value)
                        if k and (GUARD.search(n.name) or self._inline_guards(n)):
                            routers[k].guards.append(n.name)
                    if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)):
                        continue
                    verb = d.func.attr
                    if verb not in HTTP | {"route", "api_route", "websocket"}:
                        continue
                    k = key_of(f, d.func.value)
                    if k is None:
                        continue
                    p = const(d.args[0] if d.args else kwarg(d, "path") or kwarg(d, "rule"))
                    if p is None:
                        self.repo.note(f"{path}:{n.lineno}: a route path is computed at run time.")
                        continue
                    methods = [verb.upper()] if verb in HTTP else self._methods(d) or ["GET"]
                    own = [g for g in guards if not g.startswith(dotted(d.func.value) + ".")]
                    own += self._depends(kwarg(d, "dependencies"))
                    for m in methods:
                        found.append((k, RouteInfo(
                            kind="backend", method="WEBSOCKET" if verb == "websocket" else m, path=p,
                            handler=self._symbol_id(f, n.name), ref=self._ref(f, n, n.name),
                            auth=list(dict.fromkeys(own)), framework=routers[k].framework)))

        def mounts(k: Key, seen: tuple[Key, ...] = ()) -> list[tuple[str, list[str]]]:
            """Every (prefix, guards) under which this router is reachable."""
            r = routers.get(k)
            if r is None:
                return [("", [])]
            if r.is_app or k in seen:
                return [(r.prefix, r.guards)]
            out = []
            for parent, child, prefix, guards, override in includes:
                if child != k:
                    continue
                own = prefix if override and prefix is not None else clean_path(prefix or "", r.prefix)
                for up, up_guards in mounts(parent, (*seen, k)):
                    out.append((clean_path(up, own), [*up_guards, *guards, *r.guards]))
            if not out:
                self.repo.note(f"{k[0]}: router `{k[1]}` is never included, so its routes may not be reachable.")
                out = [(r.prefix, r.guards)]
            return out

        for k in {k for k, _ in found}:
            where = mounts(k)
            for owner, r in found:
                if owner != k:
                    continue
                for prefix, guards in where:
                    self.routes.append(r.model_copy(update={
                        "path": clean_path(prefix, r.path), "auth": list(dict.fromkeys([*guards, *r.auth]))}))

    def _handler(self, f: SourceFile, view: ast.AST | None) -> str | None:
        name = dotted(view)
        if name.endswith(".as_view"):
            name = name[: -len(".as_view")]
        head, _, rest = name.partition(".")
        if sid := self._symbol_id(f, name):
            return sid
        hit = self.resolver.name(f, head) if head else None
        if hit:
            return self._symbol_id(self.repo.files[hit[0]], rest or hit[1] or "")
        return None

    @staticmethod
    def _methods(call: ast.Call) -> list[str]:
        v = kwarg(call, "methods")
        return [m.upper() for e in v.elts if (m := const(e))] if isinstance(v, ast.List | ast.Tuple | ast.Set) else []

    def _depends(self, n: ast.AST | None) -> list[str]:
        out = []
        for c in ast.walk(n) if n is not None else ():
            if isinstance(c, ast.Call) and dotted(c.func).split(".")[-1] in ("Depends", "Security") and c.args:
                label = guard_label(c.args[0])
                if GUARD.search(label):
                    out.append(label)
        return out

    def _guard_aliases(self, tree: ast.Module) -> dict[str, list[str]]:
        """CurrentUser = Annotated[User, Depends(get_current_user)]"""
        out = {}
        for n in tree.body:
            if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Subscript):
                if g := self._depends(n.value):
                    out[n.targets[0].id] = g
        return out

    def _param_guards(self, fn, aliases: dict[str, list[str]], f: SourceFile) -> list[str]:
        out = []
        a = fn.args
        for default in [*a.defaults, *(d for d in a.kw_defaults if d)]:
            out += self._depends(default)
        for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]:
            if p.annotation is None:
                continue
            out += self._depends(p.annotation)
            name = dotted(p.annotation)
            if name in aliases:
                out += aliases[name]
            elif hit := self.resolver.name(f, name.split(".")[0]) if name else None:
                other = self.trees.get(hit[0])
                if other:
                    out += self._guard_aliases(other).get(name.split(".")[-1] if "." in name else hit[1] or "", [])
        return out

    @staticmethod
    def _inline_guards(fn) -> list[str]:
        """The handler itself, under some condition, answers 401 or 403 or sends the visitor to the login page."""
        out = []
        for c in (x for i in ast.walk(fn) if isinstance(i, ast.If) for x in ast.walk(i)):
            if not isinstance(c, ast.Call):
                continue
            name = dotted(c.func).split(".")[-1]
            values = [*c.args, *(k.value for k in c.keywords)]
            for v in values:
                code = v.value if isinstance(v, ast.Constant) else None
                if name in ("HTTPException", "abort", "Response", "JSONResponse", "HttpResponse", "make_response"):
                    m = re.search(r"40[13]", dotted(v)) if code is None else None
                    if code in (401, 403) or m:
                        out.append(f"inline:{code or m[0]}")
                elif name in ("redirect", "RedirectResponse") and isinstance(code, str) and re.search(r"log-?in|signin", code):
                    out.append("inline:redirect_to_login")
            if name == "url_for" and values and re.search(r"log_?in", const(values[0]) or ""):
                out.append("inline:redirect_to_login")
        return list(dict.fromkeys(out))

    # ------------------------------------------------------------ Django
    def _django(self) -> None:
        confs: dict[str, list[tuple[str, ast.Call]]] = {}
        for path, tree in self.trees.items():
            entries, is_conf = [], False
            for n in tree.body:
                target = n.targets[0] if isinstance(n, ast.Assign) else n.target if isinstance(n, ast.AugAssign) else None
                if isinstance(target, ast.Name) and target.id == "urlpatterns":
                    is_conf = True
                    for c in ast.walk(n.value):
                        if isinstance(c, ast.Call) and dotted(c.func).split(".")[-1] in ("path", "re_path", "url") and c.args:
                            entries.append((dotted(c.func).split(".")[-1], c))
            if is_conf:
                confs[path] = entries
        if not confs:
            return
        included: set[str] = set()
        edges: dict[str, list[tuple[str, str]]] = {}
        for path, entries in confs.items():
            for _, c in entries:
                view = c.args[1] if len(c.args) > 1 else None
                if isinstance(view, ast.Call) and dotted(view.func).split(".")[-1] == "include" and view.args:
                    arg = view.args[0].elts[0] if isinstance(view.args[0], ast.Tuple) and view.args[0].elts else view.args[0]
                    mod = const(arg)
                    target = self.resolver.file(self.repo.files[path], mod) if mod else None
                    if target in confs:
                        included.add(target)
                        edges.setdefault(path, []).append((const(c.args[0]) or "", target))
                    elif not dotted(arg).endswith("urls"):
                        self.repo.note(f"{path}:{c.lineno}: the included URL configuration could not be resolved.")

        def walk(path: str, prefix: str, seen: tuple[str, ...]) -> None:
            f = self.repo.files[path]
            router_prefixes = [const(c.args[0]) or "" for _, c in confs[path]
                               if any(dotted(a).endswith(".urls") for x in c.args[1:] if isinstance(x, ast.Call) for a in x.args)]
            for p in router_prefixes or [""]:
                self._drf(f, clean_path(prefix, p))
            for kind, c in confs[path]:
                raw = const(c.args[0])
                view = c.args[1] if len(c.args) > 1 else kwarg(c, "view")
                if raw is None or view is None or (isinstance(view, ast.Call) and dotted(view.func).endswith("include")):
                    continue
                if dotted(view).endswith("admin.site.urls"):
                    self.repo.note("Django admin routes are generated at run time and are not listed.")
                    continue
                if kind != "path":
                    raw = re.sub(r"\(\?P<(\w+)>[^)]*\)", r"{\1}", raw).strip("^$")
                guards = [g for x in ast.walk(view) if isinstance(x, ast.Call) and GUARD.search(g := dotted(x.func))]
                handler, more, methods = self._django_view(f, view)
                for m in methods:
                    self.routes.append(RouteInfo(
                        kind="backend", method=m, path=clean_path(prefix, raw), handler=handler, framework="Django",
                        ref=self._ref(f, c), auth=list(dict.fromkeys([*guards, *more]))))
            for p, target in edges.get(path, ()):
                if target not in seen:
                    walk(target, clean_path(prefix, p), (*seen, target))

        for path in confs:
            if path not in included:
                walk(path, "", (path,))

    def _definition(self, f: SourceFile, name: str):
        """(file, ast node) of a class or function named in f."""
        head, _, rest = name.partition(".")
        hit = self.resolver.name(f, head)
        path, wanted = (hit[0], rest or hit[1]) if hit else (f.path, name)
        for n in self.trees[path].body if path in self.trees else ():
            if isinstance(n, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef) and n.name == wanted:
                return self.repo.files[path], n
        return None

    def _django_view(self, f: SourceFile, view: ast.AST) -> tuple[str | None, list[str], list[str | None]]:
        inner = view
        while isinstance(inner, ast.Call) and not dotted(inner.func).endswith("as_view") and inner.args:
            inner = inner.args[0]  # login_required(views.x)
        name = dotted(inner).removesuffix(".as_view")
        hit = self._definition(f, name)
        if not hit:
            return None, [], [None]
        file, n = hit
        guards = [g for d in n.decorator_list if GUARD.search(g := guard_label(d))]
        methods: list[str | None] = []
        if isinstance(n, ast.ClassDef):
            guards += self._class_guards(n)
            methods = [b.name.upper() for b in n.body if isinstance(b, ast.FunctionDef | ast.AsyncFunctionDef) and b.name in HTTP]
        else:
            guards += self._inline_guards(n)
            for d in n.decorator_list:
                short = dotted(d).split(".")[-1]
                if short in ("api_view", "require_http_methods") and isinstance(d, ast.Call) and d.args \
                        and isinstance(d.args[0], ast.List | ast.Tuple):
                    methods = [m for e in d.args[0].elts if (m := const(e))]
                elif short in ("require_POST", "require_GET"):
                    methods = [short.split("_")[1]]
        return self._symbol_id(file, n.name), guards, methods or [None]

    @staticmethod
    def _class_guards(n: ast.ClassDef) -> list[str]:
        out = [b for b in map(dotted, n.bases) if re.search(r"(Required|Permission|Auth)\w*Mixin|UserPassesTest", b)]
        for b in n.body:
            if isinstance(b, ast.Assign) and dotted(b.targets[0]) == "permission_classes":
                out += [dotted(e) for e in getattr(b.value, "elts", ()) if not dotted(e).endswith("AllowAny")]
        return out

    def _drf(self, f: SourceFile, prefix: str) -> None:
        for c in ast.walk(self.trees[f.path]):
            if not (isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute) and c.func.attr == "register"
                    and len(c.args) >= 2 and (base := const(c.args[0])) is not None):
                continue
            hit = self._definition(f, dotted(c.args[1]))
            if not hit:
                continue
            file, cls = hit
            if not isinstance(cls, ast.ClassDef):
                continue
            guards = self._class_guards(cls)
            read_only = any("ReadOnly" in dotted(b) for b in cls.bases)
            for method, suffix in (("GET", ""), ("POST", ""), ("GET", "{id}"), ("PUT", "{id}"), ("PATCH", "{id}"),
                                   ("DELETE", "{id}")):
                if read_only and method != "GET":
                    continue
                self.routes.append(RouteInfo(
                    kind="backend", method=method, path=clean_path(prefix, base, suffix), auth=guards,
                    handler=self._symbol_id(file, cls.name), ref=self._ref(f, c), framework="Django REST framework"))

    # ------------------------------------------------------------ models
    def _models(self, f: SourceFile, tree: ast.Module) -> None:
        for n in ast.walk(tree):
            if not isinstance(n, ast.ClassDef):
                continue
            bases = [dotted(b) for b in n.bases]
            django = any(b in ("models.Model", "Model") for b in bases) and "django" in f.text
            sqlmodel = any(k.arg == "table" and isinstance(k.value, ast.Constant) and k.value.value for k in n.keywords)
            table, fields, relations = None, [], []
            for b in n.body:
                if isinstance(b, ast.Assign) and isinstance(b.targets[0], ast.Name):
                    name, value, annotation = b.targets[0].id, b.value, None
                elif isinstance(b, ast.AnnAssign) and isinstance(b.target, ast.Name):
                    name, value, annotation = b.target.id, b.value, b.annotation
                else:
                    if isinstance(b, ast.ClassDef) and b.name == "Meta":
                        for a in b.body:
                            if isinstance(a, ast.Assign) and dotted(a.targets[0]) == "db_table":
                                table = const(a.value)
                    continue
                if name == "__tablename__":
                    table = const(value)
                    continue
                call = dotted(value.func).split(".")[-1] if isinstance(value, ast.Call) else ""
                hint = ast.unparse(annotation) if annotation is not None else ""
                if call in ("relationship", "Relationship") or hint.startswith("relationship"):
                    target = next((c for a in getattr(value, "args", ()) if (c := const(a) or dotted(a))), "") or \
                        (re.findall(r"\w+", hint) or [name])[-1]
                    relations.append(target)
                elif call in ("Column", "mapped_column", "Field") or call.endswith("Field") or \
                        call in ("ForeignKey", "OneToOneField") or (sqlmodel and annotation is not None) or \
                        hint.startswith("Mapped["):
                    info = {"name": name, "type": hint or self._column_type(value, call)}
                    for c in ast.walk(value) if value is not None else ():
                        if isinstance(c, ast.Call) and dotted(c.func).split(".")[-1] in ("ForeignKey", "OneToOneField") and c.args:
                            info["foreign_key"] = const(c.args[0]) or dotted(c.args[0])
                    if isinstance(value, ast.Call):
                        for k in value.keywords:
                            if k.arg in ("nullable", "null", "blank", "unique", "primary_key", "index", "max_length",
                                         "foreign_key", "ondelete") and isinstance(k.value, ast.Constant):
                                info[k.arg] = k.value.value
                    if "foreign_key" in info:
                        relations.append(str(info["foreign_key"]))
                    fields.append(info)
            if django or sqlmodel or table:
                self.models.append(ModelInfo(name=n.name, table=table, fields=fields, relationships=sorted(set(relations)),
                                             ref=self._ref(f, n, n.name)))

    @staticmethod
    def _column_type(value: ast.AST | None, call: str) -> str:
        if isinstance(value, ast.Call) and call == "Column":
            return next((dotted(a) for a in value.args if dotted(a) and "ForeignKey" not in dotted(a)), "")
        return call

    # ------------------------------------------------------------ tests
    def _tests(self, f: SourceFile, tree: ast.Module) -> None:
        kind = "e2e" if re.search(r"\b(playwright|selenium)\b", f.text) else \
            "integration" if re.search(r"\b(TestClient|test_client|APIClient|AsyncClient)\b", f.text) else "unit"
        functions = []
        for n in tree.body:
            if isinstance(n, ast.ClassDef) and n.name.startswith("Test") or isinstance(n, ast.ClassDef) and \
                    any("TestCase" in dotted(b) for b in n.bases):
                functions += [(f"{n.name}.{b.name}", b) for b in n.body
                              if isinstance(b, ast.FunctionDef | ast.AsyncFunctionDef) and b.name.startswith("test")]
            elif isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name.startswith("test"):
                functions.append((n.name, n))
        for name, fn in functions:
            covers: list[str] = []
            for c in ast.walk(fn):
                if not isinstance(c, ast.Call):
                    continue
                if isinstance(c.func, ast.Attribute) and c.func.attr in HTTP and c.args:
                    p = const(c.args[0]) if not isinstance(c.args[0], ast.JoinedStr) else fstring_path(c.args[0])
                    if p and p.startswith("/"):
                        covers.append(f"{c.func.attr.upper()} {p.split('?')[0]}")
                elif sid := self._handler(f, c.func):
                    if not sid.startswith(f.path + "::"):
                        covers.append(sid)
            self.tests.append(TestInfo(name=name, kind=kind, ref=self._ref(f, fn, name), covers=sorted(set(covers))))

    # ------------------------------------------------------------ issues
    def _issues(self, f: SourceFile, tree: ast.Module) -> None:
        def add(rule, title, severity, confidence, n, detail="", category="security"):
            self.issues.append(StaticIssue(rule=rule, title=title, severity=severity, confidence=confidence,
                                           category=category, detail=detail, ref=SourceRef(
                                               path=f.path, line_start=n.lineno, line_end=n.end_lineno,
                                               excerpt=f.lines(n.lineno, n.end_lineno, 1000))))

        for scope in [tree, *(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))]:
            built = {}  # names assigned a computed string in this function
            for n in _own_nodes(scope):
                if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) and _computed_string(n.value):
                    built[n.targets[0].id] = n.value
            for c in _own_nodes(scope):
                if not isinstance(c, ast.Call):
                    continue
                name = dotted(c.func)
                last = name.split(".")[-1]
                arg = c.args[0] if c.args else None
                value = built.get(arg.id) if isinstance(arg, ast.Name) else arg
                shell = kwarg(c, "shell")
                if last in ("execute", "executemany", "executescript", "raw", "text", "read_sql") and \
                        _computed_string(value) and SQL.search(_literal_text(value)):
                    add("sql-string-building", "SQL statement built from strings", Severity.HIGH, Confidence.MEDIUM, c,
                        "Input that reaches this string can change the query. Use bound parameters.")
                elif isinstance(shell, ast.Constant) and shell.value is True and not isinstance(arg, ast.Constant) or \
                        name in ("os.system", "os.popen") and not isinstance(arg, ast.Constant):
                    add("shell-command", "Computed shell command", Severity.HIGH, Confidence.MEDIUM, c)
                elif name in ("eval", "exec") and not isinstance(arg, ast.Constant):
                    add("dynamic-eval", f"{name}() on a computed value", Severity.HIGH, Confidence.MEDIUM, c)
                elif name in ("pickle.loads", "pickle.load", "marshal.loads", "dill.loads"):
                    add("unsafe-deserialization", "Unsafe deserialization", Severity.MEDIUM, Confidence.LOW, c)
                elif name == "yaml.load" and "Safe" not in ast.unparse(c):
                    add("unsafe-yaml", "yaml.load without a safe loader", Severity.MEDIUM, Confidence.HIGH, c)
                elif name in ("hashlib.md5", "hashlib.sha1") and re.search(r"(?i)passw", ast.unparse(scope)[:5000]
                                                                           if scope is not tree else ast.unparse(c)):
                    add("weak-password-hash", "Fast hash used with passwords", Severity.HIGH, Confidence.MEDIUM, c)
                elif last in ("Markup", "mark_safe", "HTMLResponse") and _computed_string(value):
                    add("unescaped-html", "HTML built from strings without escaping", Severity.HIGH, Confidence.MEDIUM, c)
                elif last == "run" and isinstance(d := kwarg(c, "debug"), ast.Constant) and d.value is True:
                    add("debug-enabled", "Debug mode is switched on in code", Severity.MEDIUM, Confidence.MEDIUM, c,
                        category="configuration")
                elif last == "add_middleware" and "CORS" in ast.unparse(c) and "'*'" in ast.unparse(kwarg(c, "allow_origins") or c) \
                        and isinstance(d := kwarg(c, "allow_credentials"), ast.Constant) and d.value is True:
                    add("cors-wildcard", "Any origin may send credentialed requests", Severity.HIGH, Confidence.HIGH, c,
                        category="configuration")
                elif name in ("jwt.decode",) and re.search(r"['\"]verify_signature['\"]: False|verify=False", ast.unparse(c)):
                    add("jwt-unverified", "JWT signature is not verified", Severity.CRITICAL, Confidence.HIGH, c)
                elif isinstance(d := kwarg(c, "verify"), ast.Constant) and d.value is False and last in HTTP | {"request", "Client", "AsyncClient"}:
                    add("tls-unverified", "TLS certificates are not verified", Severity.MEDIUM, Confidence.HIGH, c)


SQL = re.compile(r"(?i)\b(select\s.+\sfrom|insert\s+into|update\s+\w+\s+set|delete\s+from|where\s|order\s+by)")


def _own_nodes(scope):
    """Nodes of a module or function without those of the functions nested in it."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef):
            stack.extend(ast.iter_child_nodes(n))


def _computed_string(n: ast.AST | None) -> bool:
    if isinstance(n, ast.JoinedStr):
        return any(isinstance(v, ast.FormattedValue) for v in n.values)
    if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Add | ast.Mod):
        dynamic = any(isinstance(x, ast.Name | ast.Attribute | ast.Call | ast.Subscript) for x in ast.walk(n))
        return dynamic and any(isinstance(x, ast.Constant) and isinstance(x.value, str) for x in ast.walk(n))
    return isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "format" \
        and const(n.func.value) is not None and bool(n.args or n.keywords)


def _literal_text(n: ast.AST) -> str:
    return " x ".join(x.value for x in ast.walk(n) if isinstance(x, ast.Constant) and isinstance(x.value, str))


def fstring_path(n: ast.JoinedStr) -> str:
    return "".join(v.value if isinstance(v, ast.Constant) else
                   "{" + (dotted(v.value).split(".")[-1] or "value") + "}" for v in n.values)


def _is_test_file(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.startswith("test_") or name.endswith("_test.py") or name in ("tests.py", "conftest.py")
