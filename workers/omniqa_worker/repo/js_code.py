"""Routes, components, API calls, tests and issues in JavaScript and TypeScript."""

import re

from omniqa_contracts.discovery import (
    ApiCall,
    ModelInfo,
    RouteInfo,
    SourceRef,
    StaticIssue,
    SymbolInfo,
    TestInfo,
)
from omniqa_contracts.enums import Confidence, Severity

from .index import Repo, Resolver, SourceFile, _descend, callee_name, node_text, string_value
from .languages import JS
from .python_code import GUARD, HTTP, SQL, clean_path

FUNCTIONS = {"arrow_function", "function_expression", "function", "function_declaration"}
_PAGE = re.compile(r"(?:^|/)app/(?:(.*)/)?(page|route)\.(?:tsx?|jsx?)$")
_PAGES = re.compile(r"(?:^|/)pages/(.+)\.(?:tsx?|jsx?)$")
_TEST = re.compile(r"\.(test|spec|cy|e2e)\.[cm]?[jt]sx?$|(^|/)__tests__/")


def _args(call) -> list:
    a = call.child_by_field_name("arguments")
    return [c for c in a.named_children if c.type != "comment"] if a is not None else []


def _pairs(obj) -> dict:
    """{key: value node} of an object literal."""
    out = {}
    for c in obj.named_children if obj is not None and obj.type == "object" else ():
        if c.type == "pair":
            out[node_text(c.child_by_field_name("key")).strip("'\"")] = c.child_by_field_name("value")
        elif c.type in ("shorthand_property_identifier", "method_definition"):
            out[node_text(c.child_by_field_name("name") or c)] = c
    return out


def express_path(p: str) -> str:
    return clean_path(re.sub(r":(\w+)(\([^)]*\))?[?*+]?", r"{\1}", p))


class JsCode:
    def __init__(self, repo: Repo, resolver: Resolver):
        self.repo, self.resolver = repo, resolver
        self.files = [f for f in repo.of(*JS) if f.tree is not None]
        self.routes: list[RouteInfo] = []
        self.models: list[ModelInfo] = []
        self.tests: list[TestInfo] = []
        self.issues: list[StaticIssue] = []
        self.api_calls: list[ApiCall] = []
        self.components: list[SymbolInfo] = []

    def run(self) -> None:
        self._express()
        self._next()
        for f in self.files:
            self._components(f)
            if _TEST.search(f.path):
                self._tests(f)
                continue
            if any(m in ("react-router", "react-router-dom") for m in f.modules):
                self._react_router(f)
            self._calls(f)

    def _ref(self, f: SourceFile, node, symbol: str | None = None) -> SourceRef:
        line, end = node.start_point[0] + 1, node.end_point[0] + 1
        return f.ref(node, symbol, f.lines(line, end, 4000))

    def _symbol(self, f: SourceFile, name: str | None) -> str | None:
        """Symbol id of a local or imported name."""
        if not name:
            return None
        head, _, rest = name.partition(".")
        own = {s.id.split("::", 1)[1]: s.id for s in f.symbols}
        if name in own:
            return own[name]
        hit = self.resolver.name(f, head)
        if not hit:
            return None
        table = {s.id.split("::", 1)[1]: s.id for s in self.repo.files[hit[0]].symbols}
        return table.get(rest or hit[1] or "") or table.get(head)

    # ------------------------------------------------------------ Express
    def _express(self) -> None:
        routers: dict[tuple[str, str], bool] = {}  # (file, variable) -> is the app
        exported: dict[str, str] = {}  # file -> variable of its default export
        for f in self.files:
            if not any(m == "express" for m in f.modules):
                continue
            for d in _descend(f.tree.root_node, {"variable_declarator"}):
                callee = callee_name(d.child_by_field_name("value").child_by_field_name("function")) \
                    if d.child_by_field_name("value") is not None and d.child_by_field_name("value").type == "call_expression" else None
                if callee in ("express", "express.Router", "Router"):
                    routers[f.path, node_text(d.child_by_field_name("name"))] = callee == "express"
            for n in _descend(f.tree.root_node, {"assignment_expression", "export_statement"}):
                if n.type == "assignment_expression" and node_text(n.child_by_field_name("left")) == "module.exports":
                    exported[f.path] = node_text(n.child_by_field_name("right"))
                elif n.type == "export_statement" and (v := n.child_by_field_name("value")) is not None:
                    exported[f.path] = node_text(v)
        if not routers:
            return

        def key_of(f: SourceFile, node) -> tuple[str, str] | None:
            name = node_text(node)
            if node.type == "call_expression" and node_text(node.child_by_field_name("function")) == "require":
                args = _args(node)
                target = self.resolver.file(f, string_value(args[0]) or "") if args else None
                return (target, exported.get(target, "")) if (target, exported.get(target, "")) in routers else None
            if (f.path, name) in routers:
                return f.path, name
            hit = self.resolver.name(f, name.split(".")[0])
            if hit:
                for candidate in (hit[1], exported.get(hit[0]), name.split(".")[-1]):
                    if candidate and (hit[0], candidate) in routers:
                        return hit[0], candidate
            return None

        includes: list[tuple[tuple, tuple, str, list[str]]] = []
        middleware: dict[tuple, list[tuple[int, str, str]]] = {}  # router -> (line, path prefix, guard)
        found: list[tuple[tuple, int, RouteInfo]] = []
        for f in self.files:
            for c in _descend(f.tree.root_node, {"call_expression"}):
                fn = c.child_by_field_name("function")
                if fn is None or fn.type != "member_expression":
                    continue
                verb = node_text(fn.child_by_field_name("property"))
                obj, args = fn.child_by_field_name("object"), _args(c)
                line = c.start_point[0] + 1
                path = None
                if verb in HTTP | {"all"} and obj.type == "call_expression":
                    # router.route("/x").get(a).post(b)
                    inner = obj
                    while inner is not None and inner.type == "call_expression":
                        g = inner.child_by_field_name("function")
                        if g is None or g.type != "member_expression":
                            break
                        if node_text(g.child_by_field_name("property")) == "route" and _args(inner):
                            path, obj = string_value(_args(inner)[0]), g.child_by_field_name("object")
                            break
                        inner = g.child_by_field_name("object")
                    if path is None:
                        continue
                    handlers = args
                k = key_of(f, obj)
                if k is None:
                    continue
                if verb == "use":
                    prefix = string_value(args[0]) if args else None
                    rest = args[1:] if prefix is not None else args
                    guards = [g for a in rest if (g := self._guard(a))]
                    children = [ck for a in rest if a.type in ("identifier", "member_expression", "call_expression")
                                and (ck := key_of(f, a))]
                    for child in children:
                        includes.append((k, child, prefix or "", guards))
                    if not children:
                        middleware.setdefault(k, []).extend((line, express_path(prefix or ""), g) for g in guards)
                    continue
                if verb not in HTTP | {"all"} or not args:
                    continue
                if path is None:
                    path, handlers = string_value(args[0]), args[1:]
                    if path is None:
                        if args[1:]:
                            self.repo.note(f"{f.path}:{line}: a route path is computed at run time.")
                        continue
                    if not handlers:  # app.get("setting")
                        continue
                last = handlers[-1] if handlers else None
                handler = self._symbol(f, callee_name(last)) if last is not None and last.type not in FUNCTIONS else None
                guards = [g for a in handlers[:-1] if (g := self._guard(a))]
                if last is not None and re.search(r"(?:status|sendStatus)\(\s*40([13])", node_text(last)):
                    guards.append("inline:40" + re.search(r"(?:status|sendStatus)\(\s*40([13])", node_text(last))[1])
                found.append((k, line, RouteInfo(kind="backend", method=None if verb == "all" else verb.upper(),
                                                 path=express_path(path), handler=handler, ref=self._ref(f, c),
                                                 auth=guards, framework="Express")))

        def mounts(k, seen=()) -> list[tuple[str, list[str]]]:
            if routers.get(k) or k in seen:
                return [("", [])]
            out = [(clean_path(up, prefix), [*g, *guards]) for parent, child, prefix, guards in includes if child == k
                   for up, g in mounts(parent, (*seen, k))]
            if not out:
                self.repo.note(f"{k[0]}: router `{k[1]}` is never mounted, so its routes may not be reachable.")
            return out or [("", [])]

        where = {k: mounts(k) for k in {k for k, _, _ in found}}
        for k, line, r in found:
            # Express runs middleware in order, so only what was registered above the route applies.
            above = [g for at, prefix, g in middleware.get(k, ()) if at < line and (r.path + "/").startswith(prefix.rstrip("/") + "/")]
            for prefix, guards in where[k]:
                self.routes.append(r.model_copy(update={
                    "path": express_path(clean_path(prefix, r.path)), "auth": list(dict.fromkeys([*guards, *above, *r.auth]))}))

    @staticmethod
    def _guard(node) -> str | None:
        if node.type in FUNCTIONS:
            return None
        name = callee_name(node.child_by_field_name("function") if node.type == "call_expression" else node)
        if not name or not GUARD.search(name):
            return None
        args = [s for a in _args(node) if (s := string_value(a))] if node.type == "call_expression" else []
        return f"{name}({', '.join(args)})" if args else name

    # ------------------------------------------------------------ Next.js
    def _next(self) -> None:
        if not any(re.search(r"(^|/)next\.config\.\w+$", p) or (p.endswith("package.json") and '"next"' in f.text)
                   for p, f in self.repo.files.items()):
            return
        for f in self.files:
            root = f.tree.root_node
            exports = _descend(root, {"export_statement"})
            if m := _PAGE.search(f.path):
                parts = [p for p in (m[1] or "").split("/") if p and not re.fullmatch(r"\(.*\)|@.*", p)]
                path = self._segments(parts)
                if m[2] == "page":
                    self._add_next(f, root, "frontend", None, path)
                else:
                    text = " ".join(node_text(e)[:200] for e in exports)
                    for verb in sorted(set(re.findall(r"(?:function|const)\s+(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", text))):
                        node = next((s for s in f.symbols if s.name == verb), None)
                        self._add_next(f, root, "backend", verb, path, node)
            elif (m := _PAGES.search(f.path)) and exports and not m[1].startswith("_"):
                parts = [p for p in m[1].split("/") if p != "index"]
                api = parts[:1] == ["api"]
                self._add_next(f, root, "backend" if api else "frontend", None, self._segments(parts))
            elif re.search(r"(^|/)middleware\.[jt]s$", f.path):
                self.repo.note(f"{f.path} may restrict Next.js routes; its rules are not evaluated.")

    @staticmethod
    def _segments(parts: list[str]) -> str:
        return "/" + "/".join(re.sub(r"^\[+(?:\.\.\.)?(\w+)\]+$", r"{\1}", p) for p in parts)

    def _add_next(self, f, root, kind, method, path, symbol: SymbolInfo | None = None) -> None:
        body = (symbol.ref.excerpt or "") if symbol else f.text
        guards = sorted({g for g in re.findall(r"\b(\w+)\s*\(", body)
                         if re.fullmatch(r"(?i)(get(Server)?Session|auth|require\w+|currentUser|getUser|verify\w*Token|withAuth\w*)", g)})
        self.routes.append(RouteInfo(kind=kind, method=method, path=path, handler=symbol.id if symbol else None,
                                     ref=symbol.ref if symbol else self._ref(f, root), auth=guards, framework="Next.js"))

    # ------------------------------------------------------------ React Router
    def _react_router(self, f: SourceFile) -> None:
        def add(path: str, element: str, guards: list[str], node) -> None:
            names = re.findall(r"<\s*([A-Z][\w.]*)", element) or re.findall(r"\b([A-Z]\w*)", element)
            inner = [n for n in names if not GUARD.search(n) and n != "Navigate"]
            own = [n for n in names if GUARD.search(n)] if inner else []
            self.routes.append(RouteInfo(kind="frontend", path=express_path(path), ref=self._ref(f, node),
                                         handler=self._symbol(f, inner[-1]) if inner else None,
                                         auth=list(dict.fromkeys([*guards, *own])), framework="React Router"))

        def join(prefix: str, path: str) -> str:
            return path if path.startswith("/") else f"{prefix.rstrip('/').removesuffix('/*')}/{path}"

        def jsx(node, prefix: str, guards: list[str]) -> None:
            for c in node.named_children:
                opening = c.child_by_field_name("open_tag") if c.type == "jsx_element" else c
                if c.type not in ("jsx_element", "jsx_self_closing_element") or \
                        node_text(opening.child_by_field_name("name")) != "Route":
                    jsx(c, prefix, guards)
                    continue
                attrs = {}
                for a in opening.named_children:
                    if a.type == "jsx_attribute" and len(a.named_children) > 1:
                        attrs[node_text(a.named_children[0])] = a.named_children[1]
                path_node = attrs.get("path")
                if path_node is not None and path_node.type == "jsx_expression":
                    path_node = path_node.named_children[0] if path_node.named_children else None
                path = string_value(path_node)
                if "path" in attrs and path is None:
                    self.repo.note(f"{f.path}:{c.start_point[0] + 1}: a route path is computed at run time.")
                element = node_text(attrs.get("element") or attrs.get("Component") or attrs.get("component"))
                full = join(prefix, path) if path is not None else prefix
                nested = c.type == "jsx_element" and any(
                    x.type in ("jsx_element", "jsx_self_closing_element") for x in c.named_children if x != opening)
                if (path is not None or "index" in node_text(opening)) and element and not nested:
                    add(full or "/", element, guards, c)
                more = [n for n in re.findall(r"<\s*([A-Z]\w*)", element) if GUARD.search(n)]
                if c.type == "jsx_element":
                    jsx(c, full, [*guards, *more])

        def objects(array, prefix: str, guards: list[str]) -> None:
            for o in array.named_children:
                pairs = _pairs(o)
                path = string_value(pairs.get("path"))
                full = join(prefix, path) if path is not None else prefix
                element = node_text(pairs.get("element") or pairs.get("Component"))
                more = [n for n in re.findall(r"<\s*([A-Z]\w*)", element) if GUARD.search(n)]
                children = pairs.get("children")
                if children is not None and children.type == "array":
                    objects(children, full, [*guards, *more])
                elif (path is not None or "index" in pairs) and element:
                    add(full or "/", element, guards, o)

        for c in _descend(f.tree.root_node, {"call_expression"}):
            if callee_name(c.child_by_field_name("function")) in (
                    "createBrowserRouter", "createHashRouter", "createMemoryRouter", "useRoutes"):
                args = _args(c)
                if args and args[0].type == "array":
                    objects(args[0], "", [])
                elif args:
                    self.repo.note(f"{f.path}:{c.start_point[0] + 1}: the route table is not a literal array.")
        jsx(f.tree.root_node, "", [])

    # ------------------------------------------------------------ components, calls, tests
    def _components(self, f: SourceFile) -> None:
        if f.language == "typescript":
            return
        jsx_lines = [n.start_point[0] + 1 for n in _descend(f.tree.root_node, {"jsx_element", "jsx_self_closing_element", "jsx_fragment"})]
        for s in f.symbols:
            if s.kind in ("function", "class") and s.name[:1].isupper() and "." not in s.id.split("::", 1)[1] and \
                    any(s.ref.line_start <= x <= (s.ref.line_end or 0) for x in jsx_lines):
                self.components.append(s.model_copy(update={"kind": "component"}))

    def _calls(self, f: SourceFile) -> None:
        def add(rule, title, severity, confidence, node, detail=""):
            line = node.start_point[0] + 1
            self.issues.append(StaticIssue(rule=rule, title=title, severity=severity, confidence=confidence, detail=detail,
                                           ref=f.ref(node, None, f.lines(line, node.end_point[0] + 1, 1000))))

        dynamic = {"template_string", "binary_expression"}
        for c in _descend(f.tree.root_node, {"call_expression", "assignment_expression", "jsx_attribute", "pair"}):
            if c.type == "assignment_expression":
                if node_text(c.child_by_field_name("left")).endswith((".innerHTML", ".outerHTML")) and \
                        string_value(c.child_by_field_name("right")) in (None,) and c.child_by_field_name("right").type != "string":
                    add("inner-html", "Computed HTML assigned to innerHTML", Severity.HIGH, Confidence.MEDIUM, c)
                continue
            if c.type == "jsx_attribute":
                if node_text(c).startswith("dangerouslySetInnerHTML") and "sanitize" not in node_text(c).lower():
                    add("inner-html", "dangerouslySetInnerHTML without visible sanitizing", Severity.HIGH, Confidence.LOW, c)
                continue
            if c.type == "pair":
                if re.fullmatch(r"rejectUnauthorized['\"]?\s*:\s*false", node_text(c).lstrip("'\"")):
                    add("tls-unverified", "TLS certificates are not verified", Severity.MEDIUM, Confidence.HIGH, c)
                continue
            name = callee_name(c.child_by_field_name("function")) or ""
            args = _args(c)
            if not args:
                continue
            last = name.split(".")[-1]
            text = node_text(args[0])
            computed = args[0].type == "template_string" and "${" in text or args[0].type == "binary_expression"
            if last in ("query", "execute", "raw", "exec", "$queryRawUnsafe", "$executeRawUnsafe", "all", "get", "run") and \
                    args[0].type in dynamic and computed and SQL.search(text):
                add("sql-string-building", "SQL statement built from strings", Severity.HIGH, Confidence.MEDIUM, c,
                    "Input that reaches this string can change the query. Use bound parameters.")
            elif name == "eval" and args[0].type != "string":
                add("dynamic-eval", "eval() on a computed value", Severity.HIGH, Confidence.MEDIUM, c)
            elif last in ("exec", "execSync") and computed and re.search(r"child_process", " ".join(f.modules)):
                add("shell-command", "Computed shell command", Severity.HIGH, Confidence.MEDIUM, c)
            self._api_call(f, c, name, args)

    def _api_call(self, f: SourceFile, c, name: str, args: list) -> None:
        method, target = None, args[0]
        head, _, last = name.rpartition(".")
        if name in ("fetch", "window.fetch", "axios", "$fetch", "ky"):
            options = _pairs(args[1]) if len(args) > 1 else {}
            if args[0].type == "object":
                options = _pairs(args[0])
                target = options.get("url")
            method = (string_value(options.get("method")) or "GET").upper()
        elif last in HTTP and re.search(r"(?i)(axios|api|http|client|ky|request)$", head):
            method = last.upper()
        else:
            return
        path = string_value(target)
        if path is None:
            if name in ("fetch", "axios", "window.fetch"):
                self.repo.note(f"{f.path}: an API call uses a URL computed at run time.")
            return
        # `${BASE}/items` -> /items
        path = re.sub(r"^(https?://[^/]+|\{\w+\}(?=/))", "", path).split("?")[0]
        if path.startswith("/") or head:
            self.api_calls.append(ApiCall(method=method, path=clean_path(path), ref=self._ref(f, c)))

    def _tests(self, f: SourceFile) -> None:
        kind = "e2e" if re.search(r"playwright|cypress|puppeteer", " ".join(f.modules)) or ".cy." in f.path else \
            "integration" if "supertest" in f.modules else "unit"
        for c in _descend(f.tree.root_node, {"call_expression"}):
            name = callee_name(c.child_by_field_name("function")) or ""
            args = _args(c)
            title = string_value(args[0]) if args else None
            if name.split(".")[0] not in ("it", "test") or name.split(".")[-1] in ("describe", "step", "each", "use") or \
                    title is None or len(args) < 2:
                continue
            covers = set()
            for call in _descend(args[-1], {"call_expression"}):
                fn = call.child_by_field_name("function")
                inner = callee_name(fn) or ""
                verb = inner.split(".")[-1]
                p = string_value(_args(call)[0]) if _args(call) else None
                if p and p.startswith("/") and verb in HTTP | {"goto", "visit"}:
                    covers.add((f"{verb.upper()} " if verb in HTTP else "") + p.split("?")[0])
                elif (sid := self._symbol(f, inner)) and not sid.startswith(f.path + "::"):
                    covers.add(sid)
            self.tests.append(TestInfo(name=title, kind=kind, ref=self._ref(f, c), covers=sorted(covers)))
