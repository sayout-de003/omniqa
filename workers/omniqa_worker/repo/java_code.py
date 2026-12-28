"""Spring MVC and WebFlux annotations, Spring Security rules, JPA entities, JUnit and TestNG tests."""

import re

from omniqa_contracts.discovery import ApiCall, ModelInfo, TestInfo

from .extractor import Extractor, descend, inside, literal, named, unique
from .index import SourceFile, node_text
from .python_code import clean_path

_MAPPING = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "PatchMapping": "PATCH",
            "DeleteMapping": "DELETE", "RequestMapping": None}
_GUARDS = ("PreAuthorize", "Secured", "RolesAllowed", "DenyAll")
_TYPES = ("class_declaration", "interface_declaration", "record_declaration")
_RELATIONS = ("OneToMany", "ManyToOne", "OneToOne", "ManyToMany")


def annotations(node) -> dict[str, dict]:
    """{simple name: {argument: value node}} of a declaration. A single unnamed argument is called `value`."""
    out = {}
    for m in named(node, "modifiers"):
        for a in named(m, "annotation", "marker_annotation"):
            args = {}
            given = a.child_by_field_name("arguments")
            for c in given.named_children if given is not None else ():
                if c.type == "element_value_pair":
                    args[node_text(c.child_by_field_name("key"))] = c.child_by_field_name("value")
                elif c.type != "comment":
                    args["value"] = c
            out[node_text(a.child_by_field_name("name")).rsplit(".", 1)[-1]] = args
    return out


_ANT = {"/**": "(/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}


def ant(pattern: str) -> re.Pattern:
    """Spring's path patterns: ? one character, * inside one segment, ** any number of segments."""
    tokens = re.findall(r"/\*\*$|\*\*|\*|\?|\{[^}]*\}|[\s\S]", pattern)
    return re.compile("".join(_ANT.get(t) or ("[^/]+" if len(t) > 1 else re.escape(t)) for t in tokens) + r"/?\Z")


class JavaCode(Extractor):
    languages = ("java",)

    def run(self) -> None:
        self.api_calls: list[ApiCall] = []
        self.types: dict[str, list[tuple[SourceFile, object]]] = {}
        for f in self.files:
            for t in descend(f.tree.root_node, *_TYPES):
                self.types.setdefault(node_text(t.child_by_field_name("name")), []).append((f, t))
        self.base = self._context_path()
        self.rules = self._security_rules()
        for f in self.files:
            if self.uses(f, "jakarta.ws.rs", "javax.ws.rs"):
                self.repo.note(f"{f.path}: JAX-RS routes are not extracted.")
            for t in descend(f.tree.root_node, *_TYPES):
                notes = annotations(t)
                if notes.keys() & {"RestController", "Controller"}:
                    self._controller(f, t, notes)
                elif "FeignClient" in notes:
                    self._feign(f, t, notes)
                if "Entity" in notes:
                    self._entity(f, t, notes)
            self._tests(f)

    # ---------------------------------------------------------------- constants
    def _type(self, name: str) -> tuple[SourceFile, object] | None:
        hits = self.types.get(name.rsplit(".", 1)[-1].split("<")[0], ())
        return hits[0] if len(hits) == 1 else None

    def _constant(self, f: SourceFile, node, depth: int = 0) -> str | None:
        if node is None or depth > 5:
            return None
        if (text := literal(node)) is not None:
            return text
        if node.type == "parenthesized_expression":
            return self._constant(f, node.named_children[0], depth + 1)
        if node.type == "binary_expression" and any(c.type == "+" for c in node.children):
            parts = [self._constant(f, node.child_by_field_name(s), depth + 1) for s in ("left", "right")]
            return "".join(parts) if None not in parts else None
        if node.type in ("identifier", "field_access"):
            owner, _, name = node_text(node).rpartition(".")
            found = self._type(owner) if owner else None
            where = [found] if found else [(f, t) for t in descend(f.tree.root_node, *_TYPES)] if not owner else []
            for file, t in where:
                for d in descend(t.child_by_field_name("body"), "variable_declarator"):
                    if node_text(d.child_by_field_name("name")) == name and "final" in node_text(d.parent):
                        return self._constant(file, d.child_by_field_name("value"), depth + 1)
        return None

    def _strings(self, f: SourceFile, node) -> list[str] | None:
        """Every string of an annotation value, or None when one of them is not a constant."""
        if node is None:
            return []
        items = node.named_children if node.type == "element_value_array_initializer" else [node]
        out = [self._constant(f, c) for c in items if c.type != "comment"]
        return None if None in out else out

    def _context_path(self) -> str:
        found = set()
        for path, f in self.repo.files.items():
            if not re.search(r"(^|/)src/main/resources/application\.(properties|ya?ml)$", path):
                continue
            if m := re.search(r"^\s*(?:server\.servlet\.context-path|spring\.webflux\.base-path)\s*=\s*(\S+)", f.text, re.M):
                found.add(m[1])
            elif re.search(r"^server:", f.text, re.M) and (m := re.search(r"^\s+context-path:\s*[\"']?([^\s\"'#]+)", f.text, re.M)):
                found.add(m[1])
        if len(found) == 1 and "$" not in (only := found.pop()):
            return only
        if found:
            self.repo.note("The context path of the Spring application is not a single constant, so routes are shown without it.")
        return ""

    # ---------------------------------------------------------------- routes
    def _paths(self, f: SourceFile, args: dict, node) -> list[str]:
        paths = self._strings(f, args.get("value") or args.get("path"))
        if paths is None:
            self.limit(f, node, "a route path is computed at run time.")
            return []
        return paths or [""]

    @staticmethod
    def _methods(name: str, args: dict) -> list[str | None]:
        if _MAPPING[name]:
            return [_MAPPING[name]]
        return re.findall(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\b", node_text(args.get("method"))) or [None]

    def _guards(self, f: SourceFile, notes: dict[str, dict]) -> list[str]:
        out = []
        for name in _GUARDS:
            if name in notes:
                text = self._strings(f, notes[name].get("value"))
                out.append(f"{name}({', '.join(text)})" if text else name)
        return out

    def _controller(self, f: SourceFile, t, notes: dict) -> None:
        name = node_text(t.child_by_field_name("name"))
        sources = [(f, t)]
        parents = [node_text(x) for x in descend(t.child_by_field_name("interfaces"), "type_identifier")]
        parents += [node_text(x) for x in descend(t.child_by_field_name("superclass"), "type_identifier")][:1]
        sources += [hit for p in parents if (hit := self._type(p))]
        # A mapping on the class itself wins over one it inherits.
        prefix_from = next(((sf, annotations(st)["RequestMapping"], st) for sf, st in sources
                            if "RequestMapping" in annotations(st)), None)
        prefixes = self._paths(prefix_from[0], prefix_from[1], prefix_from[2]) if prefix_from else [""]
        class_guards = self._guards(f, notes)
        own = {node_text(x.child_by_field_name("name")): x for x in named(t.child_by_field_name("body"), "method_declaration")}
        done = set()
        for sf, st in sources:
            for x in named(st.child_by_field_name("body"), "method_declaration"):
                method = node_text(x.child_by_field_name("name"))
                mappings = [(k, a) for k, a in annotations(x).items() if k in _MAPPING]
                if not mappings or (method, len(named(x.child_by_field_name("parameters"), "formal_parameter"))) in done:
                    continue
                done.add((method, len(named(x.child_by_field_name("parameters"), "formal_parameter"))))
                target, file = (own[method], f) if st is not t and method in own else (x, sf)
                on_method = {**annotations(x), **annotations(target)}
                guards = [] if "PermitAll" in on_method else self._guards(file, on_method) or class_guards
                for mapping, args in mappings:
                    for prefix in prefixes:
                        for path in self._paths(sf, args, x):
                            for verb in self._methods(mapping, args):
                                full = clean_path(prefix, path)
                                self.add_route(
                                    file, target, verb, clean_path(self.base, full), framework="Spring MVC",
                                    handler=self.symbol_id(file, target, method), symbol=f"{name}.{method}",
                                    auth=guards or self._configured(verb, full))

    def _feign(self, f: SourceFile, t, notes: dict) -> None:
        prefix = (self._strings(f, notes["FeignClient"].get("path")) or [""])[0]
        for x in named(t.child_by_field_name("body"), "method_declaration"):
            for mapping, args in annotations(x).items():
                if mapping in _MAPPING:
                    for path in self._paths(f, args, x):
                        self.api_calls.append(ApiCall(method=self._methods(mapping, args)[0], path=clean_path(prefix, path),
                                                      ref=self.ref(f, x)))

    # ---------------------------------------------------------------- Spring Security
    def _security_rules(self) -> list[tuple[str | None, list[str], str]]:
        """(method, patterns, requirement) in order. Only a single filter chain can be applied with certainty."""
        chains = [(f, x) for f in self.files for x in descend(f.tree.root_node, "method_declaration")
                  if node_text(x.child_by_field_name("type")) in ("SecurityFilterChain", "SecurityWebFilterChain")
                  or (node_text(x.child_by_field_name("name")) == "configure" and "HttpSecurity" in node_text(
                      x.child_by_field_name("parameters")))]
        if not chains:
            return []
        if len(chains) > 1 or "securityMatcher(" in node_text(chains[0][1]):
            self.repo.note("Several Spring Security filter chains exist, so their path rules were not applied to routes.")
            return []
        f, chain = chains[0]
        rules = []
        calls = [c for c in descend(chain, "method_invocation") if c.child_by_field_name("object") is not None]
        for c in sorted(calls, key=lambda c: c.child_by_field_name("name").start_byte):
            verdict, matcher = node_text(c.child_by_field_name("name")), c.child_by_field_name("object")
            if matcher.type != "method_invocation":
                continue
            kind = node_text(matcher.child_by_field_name("name"))
            args = matcher.child_by_field_name("arguments").named_children
            if kind in ("anyRequest", "anyExchange"):
                patterns, verb = ["/**"], None
            elif kind in ("requestMatchers", "antMatchers", "mvcMatchers", "pathMatchers"):
                verb = next((m[1] for a in args if (m := re.fullmatch(r"(?:HttpMethod\.)?(GET|POST|PUT|PATCH|DELETE)", node_text(a)))), None)
                rest = [a for a in args if not re.fullmatch(r"(?:HttpMethod\.)?[A-Z]+", node_text(a))]
                patterns = [self._constant(f, a) for a in rest]
                if None in patterns:
                    self.limit(f, matcher, "a Spring Security rule is computed at run time, so path rules were not applied.")
                    return []
                patterns = patterns or ["/**"]
            else:
                continue
            values = [v for a in c.child_by_field_name("arguments").named_children if (v := self._constant(f, a))]
            if verdict == "permitAll":
                rules.append((verb, patterns, ""))
            elif re.match(r"authenticated|fullyAuthenticated|has\w+|denyAll|access", verdict):
                rules.append((verb, patterns, f"security:{verdict}" + (f"({', '.join(values)})" if values else "")))
        return rules

    def _configured(self, method: str | None, path: str) -> list[str]:
        for verb, patterns, requirement in self.rules:
            if verb in (None, method) and any(ant(p).match(path) for p in patterns):
                return [requirement] if requirement else []
        return []

    # ---------------------------------------------------------------- JPA
    def _entity(self, f: SourceFile, t, notes: dict) -> None:
        name = node_text(t.child_by_field_name("name"))
        table = (self._strings(f, notes.get("Table", {}).get("name")) or [None])[0]
        fields, relations = [], []
        file, cls = f, t
        for _ in range(4):  # @MappedSuperclass parents carry columns too
            for d in named(cls.child_by_field_name("body"), "field_declaration"):
                marks = annotations(d)
                if "Transient" in marks or re.search(r"\b(static|transient)\b", " ".join(node_text(m) for m in named(d, "modifiers"))):
                    continue
                kind = node_text(d.child_by_field_name("type"))
                column = marks.get("Column") or marks.get("JoinColumn") or {}
                for v in named(d, "variable_declarator"):
                    field = node_text(v.child_by_field_name("name"))
                    if marks.keys() & set(_RELATIONS):
                        target = (re.findall(r"\w+", kind) or [field])[-1]
                        relations.append(target)
                        if marks.keys() & {"ManyToOne", "OneToOne"} and "JoinColumn" in marks:
                            fields.append({"name": (self._strings(file, column.get("name")) or [field])[0], "type": kind,
                                           "foreign_key": target, "nullable": node_text(column.get("nullable")) != "false"})
                        continue
                    info = {"name": (self._strings(file, column.get("name")) or [field])[0], "type": kind,
                            "nullable": node_text(column.get("nullable")) != "false" and not marks.keys() & {"Id", "NotNull", "NotBlank", "NotEmpty"}}
                    if "Id" in marks or "EmbeddedId" in marks:
                        info["primary_key"] = True
                    if node_text(column.get("unique")) == "true":
                        info["unique"] = True
                    if (length := node_text(column.get("length") or marks.get("Size", {}).get("max"))).isdigit():
                        info["max_length"] = int(length)
                    fields.append(info)
            parent = descend(cls.child_by_field_name("superclass"), "type_identifier")
            hit = self._type(node_text(parent[0])) if parent else None
            if parent and not hit:
                self.limit(f, t, f"the parent class {node_text(parent[0])} was not found, so inherited columns are missing.")
            if not hit or not annotations(hit[1]).keys() & {"MappedSuperclass", "Entity"}:
                break
            file, cls = hit
        self.models.append(ModelInfo(name=name, table=table, fields=fields, relationships=sorted(set(relations)),
                                     ref=self.ref(f, t, name)))

    # ---------------------------------------------------------------- tests
    def _tests(self, f: SourceFile) -> None:
        if not self.uses(f, "org.junit", "org.testng"):
            return
        kind = "e2e" if self.uses(f, "org.openqa.selenium", "com.microsoft.playwright", "com.codeborne.selenide") else \
            "integration" if re.search(r"@(SpringBootTest|WebMvcTest|WebFluxTest|DataJpaTest|Testcontainers)\b|\bMockMvc\b|\bTestRestTemplate\b", f.text) else "unit"
        for x in descend(f.tree.root_node, "method_declaration"):
            if not annotations(x).keys() & {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory"}:
                continue
            owner = inside(x, *_TYPES)
            name = f"{node_text(owner.child_by_field_name('name'))}.{node_text(x.child_by_field_name('name'))}" if owner else \
                node_text(x.child_by_field_name("name"))
            covers = []
            for c in descend(x, "method_invocation"):
                call, args = node_text(c.child_by_field_name("name")), c.child_by_field_name("arguments").named_children
                path = self._constant(f, args[0]) if args else None
                if path and path.startswith("/"):
                    m = re.match(r"(get|post|put|patch|delete)(ForEntity|ForObject)?$", call)
                    chained = re.search(r"\.(get|post|put|patch|delete)\(\)$", node_text(c.child_by_field_name("object")))
                    verb = m[1] if m else chained[1] if call in ("uri", "path") and chained else ""
                    covers.append(f"{verb.upper()} {path.split('?')[0]}".strip())
                elif not re.match(r"assert|verify|when|given", call):
                    hit = self.by_name(call, kinds=("method",))
                    if hit and not hit.startswith(f.path + "::"):
                        covers.append(hit)
            self.tests.append(TestInfo(name=name, kind=kind, ref=self.ref(f, x, name), covers=sorted(unique(covers))))
