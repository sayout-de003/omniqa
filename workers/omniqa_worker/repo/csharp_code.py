"""ASP.NET Core controllers and minimal APIs, Entity Framework Core models, xUnit, NUnit and MSTest tests."""

import re
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ModelInfo, TestInfo

from .extractor import Extractor, descend, inside, literal, named, unique
from .index import SourceFile, node_text
from .python_code import clean_path

_HTTP = {f"Http{v.title()}": v for v in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")}
_MAP = {f"Map{v.title()}": v for v in ("GET", "POST", "PUT", "PATCH", "DELETE")} | {"Map": None, "MapMethods": None}
_ROUTERS = re.compile(r"\b(WebApplication|IEndpointRouteBuilder|RouteGroupBuilder)\b")
_DENIED = re.compile(r"\b(Unauthorized|Forbid)\s*\(|Status(401|403)\w*")
_TYPES = ("class_declaration", "record_declaration")


def attributes(node) -> list[tuple[str, list, dict]]:
    """[(name without the Attribute suffix, unnamed arguments, named arguments)]"""
    out = []
    for lst in named(node, "attribute_list"):
        for a in named(lst, "attribute"):
            plain, by_name = [], {}
            for x in descend(a, "attribute_argument"):
                parts = x.named_children
                key = x.child_by_field_name("name")
                if key is not None and len(parts) > 1:
                    by_name[node_text(key)] = parts[-1]
                elif len(parts) == 1 and parts[0].type == "assignment_expression":
                    by_name[node_text(parts[0].child_by_field_name("left"))] = parts[0].child_by_field_name("right")
                elif parts:
                    plain.append(parts[-1])
            out.append((node_text(a.child_by_field_name("name")).rsplit(".", 1)[-1].removesuffix("Attribute"), plain, by_name))
    return out


def template(path: str) -> str:
    """{id:int?}, {page=1}, {*slug} and {name?} become {name}."""
    return re.sub(r"\{\*{0,2}(\w+)[^}]*\}", r"{\1}", path)


@dataclass(eq=False)
class Group:
    known: bool = True
    parent: "Group | None" = None
    prefix: str = ""
    guards: list[str] = field(default_factory=list)
    anonymous: bool = False
    where: str = ""

    def full(self) -> tuple[str, list[str], list[str]]:
        prefix, guards, notes = self.parent.full() if self.parent else ("", [], [])
        return clean_path(prefix, self.prefix), [*guards, *self.guards], notes if self.known else [*notes, self.where]


@dataclass
class Endpoint:
    group: Group
    method: str | None
    path: str
    handler: str | None
    file: SourceFile
    node: object
    guards: list[str]
    anonymous: bool = False


class CSharpCode(Extractor):
    languages = ("csharp",)

    def run(self) -> None:
        self.types: dict[str, list[tuple[SourceFile, object]]] = {}
        self.methods: dict[str, list[tuple[SourceFile, object]]] = {}
        for f in self.files:
            for t in descend(f.tree.root_node, *_TYPES):
                self.types.setdefault(node_text(t.child_by_field_name("name")), []).append((f, t))
            for m in descend(f.tree.root_node, "method_declaration", "local_function_statement"):
                self.methods.setdefault(node_text(m.child_by_field_name("name")), []).append((f, m))
            if re.search(r"\bFallbackPolicy\s*=(?!\s*null)", f.text):
                self.repo.note(f"{f.path} sets a fallback authorization policy. Routes shown without a check may still need a signed-in user.")
        self._conventional()
        self._minimal()
        for f in self.files:
            for t in descend(f.tree.root_node, "class_declaration"):
                self._controller(f, t)
        self._entities()
        for f in self.files:
            self._tests(f)

    def _constant(self, node) -> str | None:
        """A string literal, or a constant that is defined once in the repository."""
        if node is None or (text := literal(node)) is not None:
            return text if node is not None else None
        if node.type in ("identifier", "member_access_expression"):
            name = node_text(node).rsplit(".", 1)[-1]
            hits = [d for f in self.files for d in descend(f.tree.root_node, "field_declaration") if re.search(rf"\bconst\b[^=]*\b{name}\s*=", node_text(d))]
            values = [literal(x) for d in hits for x in descend(d, "string_literal")]
            return values[0] if len(values) == 1 else None
        return None

    # ---------------------------------------------------------------- controllers
    def _conventional(self) -> None:
        """MapControllerRoute patterns, and a check that covers every controller."""
        self.patterns, self.all_controllers = [], []
        for f in self.files:
            for c in descend(f.tree.root_node, "invocation_expression"):
                fn = c.child_by_field_name("function")
                name = node_text(fn.child_by_field_name("name")) if fn.type == "member_access_expression" else ""
                if name == "MapControllerRoute":
                    given = {node_text(a.child_by_field_name("name")): a.named_children[-1] for a in named(c.child_by_field_name("arguments"), "argument")}
                    pattern = given.get("pattern")
                    if pattern is None:
                        plain = [a.named_children[-1] for a in named(c.child_by_field_name("arguments"), "argument") if a.child_by_field_name("name") is None]
                        pattern = plain[1] if len(plain) > 1 else None
                    text = self._constant(pattern)
                    if text is None:
                        self.limit(f, c, "a conventional route is computed at run time.")
                    else:
                        self.patterns.append(text)
                elif name == "MapDefaultControllerRoute":
                    self.patterns.append("{controller=Home}/{action=Index}/{id?}")
                elif name == "RequireAuthorization" and re.search(r"\.Map(Default)?Controller(s|Route)\(", node_text(fn)):
                    self.all_controllers.append("RequireAuthorization")

    def _authorize(self, marks: list) -> list[str] | None:
        """Access checks; None when the attributes say that anyone may call it."""
        names = [n for n, _, _ in marks]
        if "AllowAnonymous" in names:
            return None
        out = []
        for name, plain, by_name in marks:
            if name.endswith("Authorize"):
                detail = [v for x in [*plain, *(by_name[k] for k in ("Roles", "Policy") if k in by_name)] if (v := self._constant(x))]
                out.append(f"{name}({', '.join(detail)})" if detail else name)
        return out

    def _parents(self, f: SourceFile, t) -> list[tuple[SourceFile, object]]:
        out, current = [(f, t)], t
        for _ in range(4):
            bases = [node_text(b).split("<")[0].rsplit(".", 1)[-1] for x in named(current, "base_list") for b in x.named_children]
            hit = next((self.types[b][0] for b in bases if len(self.types.get(b, ())) == 1), None)
            if not hit or hit in out:
                break
            out.append(hit)
            current = hit[1]
        return out

    def _controller(self, f: SourceFile, t) -> None:
        name = node_text(t.child_by_field_name("name"))
        lineage = self._parents(f, t)
        marks = [m for _, x in lineage for m in attributes(x)]
        own_names = {m[0] for m in attributes(t)}
        bases = " ".join(node_text(b) for _, x in lineage for b in named(x, "base_list"))
        if "abstract" in [node_text(m) for m in named(t, "modifier")] or "NonController" in own_names or not (
                "ApiController" in {m[0] for m in marks} or re.search(r"\bController(Base)?\b", bases)):
            return
        short = name.removesuffix("Controller")
        # The nearest class that has a [Route] decides.
        routes = next((r for _, x in lineage if (r := [m for m in attributes(x) if m[0] == "Route"])), [])
        area = next((self._constant(m[1][0]) for m in marks if m[0] == "Area" and m[1]), None)
        prefixes = []
        for _, plain, _ in routes:
            text = self._constant(plain[0]) if plain else None
            if text is None:
                self.limit(f, t, "a route prefix is computed at run time.")
            else:
                prefixes.append(text)
        on_class = self._authorize(marks)
        for m in named(t.child_by_field_name("body"), "method_declaration"):
            words = [node_text(x) for x in named(m, "modifier")]
            own = attributes(m)
            if "public" not in words or "static" in words or "override" in words or any(n == "NonAction" for n, _, _ in own):
                continue
            action = node_text(m.child_by_field_name("name"))
            guards = self._authorize(own)
            guards = [] if guards is None else unique([*self.all_controllers, *(on_class or []), *guards]) if on_class is not None or guards else []
            guards += self._denies(m)
            verbs = [(v, a) for n, a, _ in own if (v := _HTTP.get(n))]
            for n, a, _ in own:
                if n == "AcceptVerbs":
                    verbs += [(v.upper(), []) for x in a if (v := self._constant(x))]
            templates = [a for n, a, _ in own if n == "Route"]
            if not verbs and not templates and prefixes and not routes:
                continue
            paths = []
            for verb, a in verbs or [(None, [])]:
                for given in [a] if a or not templates else templates:
                    text = self._constant(given[0]) if given else ""
                    if text is None:
                        self.limit(f, m, "a route path is computed at run time.")
                    elif prefixes or given:
                        paths += [(verb, text if text.startswith(("/", "~/")) else f"{p}/{text}") for p in prefixes or [""]]
                    else:
                        paths += self._by_convention(f, m, verb, short, action)
            for verb, path in paths:
                values = {"controller": short, "action": action.removesuffix("Async"), "area": area or ""}
                path = re.sub(r"\[(controller|action|area)\]", lambda x, v=values: v[x[1].lower()], path.removeprefix("~"), flags=re.I)
                self.add_route(f, m, verb, template(path), framework="ASP.NET Core", handler=self.symbol_id(f, m, action),
                               symbol=f"{name}.{action}", auth=guards)

    def _by_convention(self, f: SourceFile, m, verb: str | None, controller: str, action: str) -> list[tuple[str | None, str]]:
        """Only patterns of the shape {controller}/{action}/{id?} say which path reaches an action."""
        out = []
        for p in self.patterns:
            shape = re.fullmatch(r"((?:[\w-]+/)*)\{controller(?:=\w+)?\}/\{action(?:=\w+)?\}(?:/\{(\w+)\??\})?", p.strip("/"))
            if shape:
                has = shape[2] and any(node_text(x.child_by_field_name("name")) == shape[2] for x in descend(m, "parameter"))
                out.append((verb, f"{shape[1]}{controller}/{action.removesuffix('Async')}" + (f"/{{{shape[2]}}}" if has else "")))
            else:
                self.repo.note(f"The conventional route {p!r} is not evaluated.")
        if not self.patterns:
            self.limit(f, m, f"no route leads to {controller}.{action}, as far as the source shows.")
        return out

    @staticmethod
    def _denies(node) -> list[str]:
        for i in descend(node, "if_statement", "conditional_expression", "switch_expression"):
            if m := _DENIED.search(node_text(i)):
                return ["inline:" + (m[2] or {"Unauthorized": "401", "Forbid": "403"}[m[1]])]
        return []

    # ---------------------------------------------------------------- minimal APIs
    def _minimal(self) -> None:
        self.endpoints: list[Endpoint] = []
        self.called: set[int] = set()
        waiting = []
        for f in self.files:
            if "." + "Map" not in f.text:
                continue
            top = named(f.tree.root_node, "global_statement")
            self._statements(f, top, {}, ())
            for m in descend(f.tree.root_node, "method_declaration"):
                if any(_ROUTERS.search(node_text(p.child_by_field_name("type"))) for p in self._parameters(m)):
                    waiting.append((f, m))
                else:
                    self._statements(f, [m.child_by_field_name("body")], {}, ())
        for f, m in waiting:
            if m.id not in self.called:
                name = node_text(m.child_by_field_name("name"))
                self._enter(f, m, Group(known=False, where=f"{f.path}: no call of {name}() with a known router was found"), ())
        for e in self.endpoints:
            prefix, guards, notes = e.group.full()
            for n in notes:
                self.repo.note(f"{n}, so a prefix or an access check may be missing from its routes.")
            guards = [] if e.anonymous or e.group.anonymous else [*guards, *e.guards]
            inline = [g for g in e.guards if g.startswith("inline:")] if e.anonymous else []
            self.add_route(e.file, e.node, e.method, template(clean_path(prefix, e.path)), framework="ASP.NET Core",
                           handler=e.handler, auth=[*guards, *inline])

    @staticmethod
    def _parameters(m) -> list:
        return named(m.child_by_field_name("parameters"), "parameter")

    def _enter(self, f: SourceFile, m, group: Group, stack: tuple) -> Group | None:
        if m.id in stack or len(stack) > 8:
            return None
        self.called.add(m.id)
        env = {node_text(p.child_by_field_name("name")): group for p in self._parameters(m)
               if _ROUTERS.search(node_text(p.child_by_field_name("type")))}
        return self._statements(f, [m.child_by_field_name("body")], env, (*stack, m.id))

    def _statements(self, f: SourceFile, nodes: list, env: dict, stack: tuple) -> Group | None:
        result = None
        for s in nodes:
            if s is None or s.type in ("class_declaration", "method_declaration"):
                continue
            if s.type == "variable_declarator":
                v = s.named_children[-1] if len(s.named_children) > 1 else None
                if v is not None and (g := self._group(f, v, env, stack)):
                    env[node_text(s.child_by_field_name("name"))] = g
            elif s.type == "return_statement" and s.named_children:
                result = self._group(f, s.named_children[0], env, stack) or result
            elif s.type in ("invocation_expression", "assignment_expression"):
                self._group(f, s.named_children[-1] if s.type == "assignment_expression" else s, env, stack)
            elif s.type != "lambda_expression":
                result = self._statements(f, s.named_children, env, stack) or result
        return result

    def _group(self, f: SourceFile, node, env: dict, stack: tuple) -> "Group | Endpoint | None":
        if node.type == "await_expression":
            return self._group(f, node.named_children[0], env, stack)
        if node.type == "identifier":
            name = node_text(node)
            # `app` in top-level statements is the WebApplication that builder.Build() returned.
            return env.get(name)
        if node.type != "invocation_expression":
            return None
        fn = node.child_by_field_name("function")
        args = [a.named_children[-1] for a in named(node.child_by_field_name("arguments"), "argument") if a.named_children]
        if fn.type != "member_access_expression":
            return None
        owner, name = fn.child_by_field_name("expression"), node_text(fn.child_by_field_name("name")).split("<")[0]
        if name == "Build" and "uilder" in node_text(owner):
            return Group()
        if re.fullmatch(r"WebApplication\.Create", f"{node_text(owner)}.{name}"):
            return Group()
        if name == "UseEndpoints" and args and args[0].type == "lambda_expression":
            names = re.findall(r"\w+", node_text(args[0].child_by_field_name("parameters")))
            self._statements(f, [args[0].child_by_field_name("body")], {**env, **({names[-1]: Group()} if names else {})}, stack)
            return None
        base = self._group(f, owner, env, stack)
        if base is None:
            hits = self.methods.get(name, [])
            passed = [g for a in args if isinstance(g := self._group(f, a, env, stack), Group)]
            if passed and len(hits) == 1:  # Endpoints.Map(app)
                return self._enter(*hits[0], passed[0], stack)
            return None
        if name == "RequireAuthorization":
            detail = [t for a in args if (t := self._constant(a))]
            base.guards.append(f"RequireAuthorization({', '.join(detail)})" if detail else "RequireAuthorization")
            return base
        if name == "AllowAnonymous":
            base.anonymous = True
            return base
        if isinstance(base, Endpoint):
            return base
        if name == "MapGroup":
            path = self._constant(args[0]) if args else ""
            if path is None:
                self.limit(f, node, "a route prefix is computed at run time.")
            return Group(parent=base, prefix=path or "")
        if name in _MAP and len(args) >= 2:
            path = self._constant(args[0])
            if path is None:
                self.limit(f, node, "a route path is computed at run time.")
                return None
            methods = re.findall(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", node_text(args[1]).upper()) if name == "MapMethods" else [_MAP[name]]
            handler, checks = self._handler(f, args[-1])
            first = None
            shared: list[str] = checks  # a later RequireAuthorization covers every method of MapMethods
            for m in methods or [None]:
                e = Endpoint(base, m, path, handler, f, node.child_by_field_name("arguments"), shared)
                self.endpoints.append(e)
                first = first or e
            return first
        hits = [h for h in self.methods.get(name, []) if self._parameters(h[1]) and "this" in node_text(self._parameters(h[1])[0]).split()]
        if len(hits) == 1:  # app.MapOrders()
            return self._enter(*hits[0], base, stack) or base
        if len(hits) > 1:
            self.limit(f, node, f"several methods are called {name}(), so its routes may miss a prefix.")
        return base

    def _handler(self, f: SourceFile, node) -> tuple[str | None, list[str]]:
        if node.type == "lambda_expression":
            guards = [g for a in [attributes(node)] for g in self._authorize(a) or []]
            return None, guards + self._denies(node)
        if node.type not in ("identifier", "member_access_expression"):
            return None, []
        owner, _, name = node_text(node).rpartition(".")
        hits = [(g, m) for g, m in self.methods.get(name, []) if (g is f if not owner else node_text(
            (inside(m, *_TYPES) or m).child_by_field_name("name")) == owner.rsplit(".", 1)[-1])]
        if len(hits) != 1:
            return None, []
        g, m = hits[0]
        return self.symbol_id(g, m, name), [*(self._authorize(attributes(m)) or []), *self._denies(m)]

    # ---------------------------------------------------------------- Entity Framework Core
    def _entities(self) -> None:
        sets: dict[str, str] = {}
        tables: dict[str, str | None] = {}
        for f in self.files:
            for t in descend(f.tree.root_node, "class_declaration"):
                if not re.search(r"\b\w*DbContext\b", " ".join(node_text(b) for b in named(t, "base_list"))):
                    continue
                for p in descend(t, "property_declaration"):
                    if m := re.match(r"DbSet<([\w.]+)>\??$", node_text(p.child_by_field_name("type"))):
                        sets[m[1].rsplit(".", 1)[-1]] = node_text(p.child_by_field_name("name"))
            for m in re.finditer(r"\bEntity<(\w+)>[\s\S]{0,2000}?\.ToTable\(\s*\"([^\"]+)\"", f.text):
                if "Entity<" not in m[0][8:]:
                    tables[m[1]] = m[2]
            for m in re.finditer(r"IEntityTypeConfiguration<(\w+)>[\s\S]*?\.ToTable\(\s*\"([^\"]+)\"", f.text):
                tables[m[1]] = m[2]
        entities = {n for n in {*sets, *tables} if len(self.types.get(n, ())) == 1}
        for name in sorted(entities):
            f, t = self.types[name][0]
            own = next((self._constant(a[0]) for n, a, _ in attributes(t) if n == "Table" and a), None)
            fields, relations = [], []
            for _, cls in self._parents(f, t):
                for p in named(cls.child_by_field_name("body"), "property_declaration"):
                    marks = {n: (a, k) for n, a, k in attributes(p)}
                    words = {node_text(m) for m in named(p, "modifier")}
                    if "public" not in words or "static" in words or "NotMapped" in marks or "accessor" not in " ".join(c.type for c in p.named_children):
                        continue
                    kind, prop = node_text(p.child_by_field_name("type")), node_text(p.child_by_field_name("name"))
                    inner = (re.findall(r"\w+", kind) or [""])[-1]
                    if inner in entities:
                        relations.append(inner)
                        continue
                    info = {"name": prop, "type": kind, "nullable": kind.endswith("?") and "Required" not in marks}
                    if "Column" in marks and marks["Column"][0] and (column := self._constant(marks["Column"][0][0])):
                        info["name"] = column
                    if "Key" in marks or prop in ("Id", f"{name}Id"):
                        info["primary_key"] = True
                    size = marks.get("MaxLength") or marks.get("StringLength")
                    if size and size[0] and node_text(size[0][0]).isdigit():
                        info["max_length"] = int(node_text(size[0][0]))
                    if (m := re.fullmatch(r"(\w+)Id", prop)) and m[1] in entities:
                        info["foreign_key"] = m[1]
                    fields.append(info)
            self.models.append(ModelInfo(name=name, table=own or tables.get(name) or sets.get(name), fields=fields,
                                         relationships=sorted(set(relations)), ref=self.ref(f, t, name)))

    # ---------------------------------------------------------------- tests
    def _tests(self, f: SourceFile) -> None:
        if not re.search(r"\b(Xunit|NUnit\.Framework|Microsoft\.VisualStudio\.TestTools)\b", f.text) and "[Fact" not in f.text:
            return
        kind = "e2e" if re.search(r"\b(OpenQA\.Selenium|Microsoft\.Playwright)\b", f.text) else \
            "integration" if re.search(r"\b(WebApplicationFactory|TestServer|HttpClient)\b", f.text) else "unit"
        for m in descend(f.tree.root_node, "method_declaration"):
            if not {n for n, _, _ in attributes(m)} & {"Fact", "Theory", "Test", "TestCase", "TestCaseSource", "TestMethod", "DataTestMethod"}:
                continue
            owner = inside(m, *_TYPES)
            name = node_text(m.child_by_field_name("name"))
            name = f"{node_text(owner.child_by_field_name('name'))}.{name}" if owner is not None else name
            covers = []
            for c in descend(m, "invocation_expression"):
                call = node_text(c.child_by_field_name("function")).split("<")[0].rsplit(".", 1)[-1]
                args = [a.named_children[-1] for a in named(c.child_by_field_name("arguments"), "argument") if a.named_children]
                path = literal(args[0]) if args else None
                if (v := re.match(r"(Get|Post|Put|Patch|Delete)\w*Async$", call)) and path is not None and re.match(r"/|[a-z]", path) and "://" not in path:
                    covers.append(f"{v[1].upper()} /{path.lstrip('/').split('?')[0]}")
                elif (hit := self.by_name(call, kinds=("method",))) and not hit.startswith(f.path + "::"):
                    covers.append(hit)
            self.tests.append(TestInfo(name=name, kind=kind, ref=self.ref(f, m, name), covers=sorted(unique(covers))))
