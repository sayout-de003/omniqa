"""Laravel and Symfony routes, Eloquent and Doctrine models, PHPUnit and Pest tests."""

import re
from dataclasses import dataclass, replace

import yaml
from omniqa_contracts.discovery import ModelInfo, TestInfo

from .extractor import VERBS, Extractor, descend, guard, literal, named, unique
from .index import SourceFile, node_text
from .python_code import clean_path
from .schemas_code import _balanced

_LARAVEL_GUARD = re.compile(r"^(auth|can|role|permission|verified|signed|ability|abilities|password\.confirm)\b")
_RESOURCE = {"index": ("GET", ""), "create": ("GET", "/create"), "store": ("POST", ""), "show": ("GET", "/{}"),
             "edit": ("GET", "/{}/edit"), "update": ("PUT", "/{}"), "destroy": ("DELETE", "/{}")}
_INLINE = re.compile(r"abort(?:_if|_unless)?\s*\([^;]*?\b(401|403)\b|(?:\$this->|Gate::)(authorize|allowIf|denyIf|denyAccessUnlessGranted)\s*\(\s*(?:'([^']*)'|\"([^\"]*)\")?")
_ELOQUENT = r"hasMany|hasOne|belongsTo|belongsToMany|morphMany|morphOne|morphToMany|hasManyThrough|hasOneThrough"


@dataclass(frozen=True)
class Group:
    prefix: str = ""
    guards: tuple[str, ...] = ()
    controller: str = ""


def arguments(node) -> list:
    return [a for a in (node.child_by_field_name("arguments") or node.child_by_field_name("parameters")).named_children
            if a.type == "argument"] if node is not None and (node.child_by_field_name("arguments") or node.child_by_field_name("parameters")) else []


def value(argument):
    """The expression of an argument, without the name of a named one."""
    return argument.named_children[-1] if argument is not None and argument.named_children else None


def items(node) -> list[tuple[object, object]]:
    """(key node or None, value node) of an array literal."""
    out = []
    for e in named(node, "array_element_initializer"):
        parts = e.named_children
        out.append((parts[0], parts[1]) if len(parts) == 2 else (None, parts[0]) if parts else (None, None))
    return out


def strings(node) -> list[str] | None:
    """A string or an array of strings. None when something in it is computed."""
    if node is None:
        return []
    values = [v for _, v in items(node)] if node.type == "array_creation_expression" else [node]
    out = [class_name(v) or literal(v) for v in values]
    return None if None in out else out


def class_name(node) -> str | None:
    """User::class -> User"""
    if node is not None and node.type == "class_constant_access_expression" and node_text(node).endswith("::class"):
        return node_text(node)[:-7].rsplit("\\", 1)[-1]
    return None


def optional(path: str) -> str:
    return re.sub(r"\{(\w+)(?::\w+)?\?\}", r"{\1}", re.sub(r"\{(\w+):\w+\}", r"{\1}", path))


class PhpCode(Extractor):
    languages = ("php",)

    def run(self) -> None:
        self.classes: dict[str, list[tuple[SourceFile, object]]] = {}
        for f in self.files:
            for c in descend(f.tree.root_node, "class_declaration"):
                self.classes.setdefault(node_text(c.child_by_field_name("name")), []).append((f, c))
        self.composer = next((f.text for p, f in self.repo.files.items() if p.rsplit("/", 1)[-1] == "composer.json"), "")
        self._laravel()
        self._symfony()
        tables = self._migrations()
        for f in self.files:
            for c in descend(f.tree.root_node, "class_declaration"):
                self._eloquent(f, c, tables)
                self._doctrine(f, c)
            self._tests(f)
        used = {m.table for m in self.models}
        self.models += [ModelInfo(name=t, table=t, fields=fields, relationships=relations, ref=ref)
                        for t, (fields, relations, ref) in tables.items() if t not in used]

    # ---------------------------------------------------------------- classes and methods
    def _class(self, f: SourceFile, name: str) -> tuple[SourceFile, object] | None:
        hits = self.classes.get(name.rsplit("\\", 1)[-1], [])
        if len(hits) > 1:
            path = next((p for m in f.modules if m.rsplit("\\", 1)[-1] == name and (p := self.resolver.file(f, m))), None)
            hits = [h for h in hits if h[0].path == path] or [h for h in hits if h[0] is f]
        return hits[0] if len(hits) == 1 else None

    @staticmethod
    def _method(cls, name: str):
        return next((m for m in named(cls.child_by_field_name("body"), "method_declaration")
                     if node_text(m.child_by_field_name("name")).lower() == name.lower()), None)

    def _action(self, f: SourceFile, cls: str, method: str) -> tuple[str | None, list[str]]:
        """(symbol id, access checks of the controller)"""
        hit = self._class(f, cls) if cls else None
        target = self._method(hit[1], method) if hit else None
        if target is None:
            return None, []
        return self.symbol_id(hit[0], target, node_text(target.child_by_field_name("name"))), \
            [*self._constructor(hit[1], method), *self._inline(target)]

    def _constructor(self, cls, method: str) -> list[str]:
        """$this->middleware('auth')->only('save') in a Laravel controller."""
        out = []
        for c in descend(self._method(cls, "__construct"), "expression_statement"):
            text = node_text(c)
            m = re.match(r"\$this->middleware\(\s*(\[[^\]]*\]|'[^']*'|\"[^\"]*\")\s*\)(.*)", text, re.S)
            if not m:
                continue
            chosen = {k: set(re.findall(r"['\"](\w+)['\"]", v)) for k, v in re.findall(r"->(only|except)\(([^;]*?)\)(?=->|;|$)", m[2])}
            if ("only" in chosen and method not in chosen["only"]) or method in chosen.get("except", ()):
                continue
            out += self._middleware(re.findall(r"['\"]([^'\"]+)['\"]", m[1]))
        return out

    @staticmethod
    def _middleware(names: list[str]) -> list[str]:
        return [n for n in names if _LARAVEL_GUARD.match(n) or guard(n)]

    @staticmethod
    def _inline(node) -> list[str]:
        return unique(f"inline:{m[1]}" if m[1] else f"{m[2]}({m[3] or m[4] or ''})" for m in _INLINE.finditer(node_text(node)))

    # ---------------------------------------------------------------- Laravel
    def _laravel(self) -> None:
        if not re.search(r'"laravel/(framework|lumen-framework)"', self.composer) and not any("Facades\\Route" in m for f in self.files for m in f.modules):
            return
        self.loaded: set[str] = set()
        files = {f.path: f for f in self.files if re.search(r"(^|/)routes/[^/]+\.php$", f.path)}
        for path, f in files.items():
            name = path.rsplit("/", 1)[-1]
            if name in ("web.php", "api.php"):
                self._routes_file(f, Group(self._api_prefix() if name == "api.php" else ""))
        for path, f in files.items():
            if path not in self.loaded and path.rsplit("/", 1)[-1] not in ("console.php", "channels.php") and "Route::" in f.text:
                self.repo.note(f"{path}: it is not known where this file is loaded, so a prefix or middleware may be missing from its routes.")
                self._routes_file(f, Group())

    def _api_prefix(self) -> str:
        for f in self.files:
            if f.path.endswith("bootstrap/app.php"):
                if m := re.search(r"apiPrefix\s*:\s*['\"]([^'\"]*)", f.text):
                    return m[1]
            elif f.path.endswith("RouteServiceProvider.php") and (m := re.search(r"Route::([^;]*?)routes/api\.php", f.text, re.S)):
                p = re.search(r"prefix\(\s*['\"]([^'\"]*)", m[1])
                return p[1] if p else ""
        return "api"  # the framework's default

    def _routes_file(self, f: SourceFile, g: Group) -> None:
        self.loaded.add(f.path)
        self._statements(f, f.tree.root_node, g)

    def _statements(self, f: SourceFile, body, g: Group) -> None:
        for s in body.named_children if body is not None else ():
            if s.type != "expression_statement":
                if s.type in ("if_statement", "compound_statement", "foreach_statement", "else_clause"):
                    if s.type == "foreach_statement":
                        self.limit(f, s, "routes made in a loop are shown once, or not at all.")
                    self._statements(f, s, g)
                continue
            e = s.named_children[0] if s.named_children else None
            if e is None:
                continue
            if e.type in ("require_expression", "require_once_expression", "include_expression", "include_once_expression"):
                self._load(f, e, g)
            elif node_text(e).startswith(("Route::", "\\Route::")):
                self._route(f, e, g)

    def _load(self, f: SourceFile, node, g: Group) -> bool:
        """require __DIR__.'/auth.php' or base_path('routes/admin.php')"""
        m = re.search(r"['\"]/?((?:[\w.-]+/)*[\w.-]+\.php)['\"]", node_text(node))
        here = f.path.rsplit("/", 1)[0]
        target = m and next((x for x in self.files if x.path == f"{here}/{m[1]}" or (
            "base_path" in node_text(node) and (x.path == m[1] or x.path.endswith("/" + m[1])))), None)
        if target and target is not f:
            self._routes_file(target, g)
        else:
            self.limit(f, node, "an included route file could not be resolved.")
        return bool(target)

    @staticmethod
    def _chain(node) -> list[tuple[str, list, object]]:
        """Route::a(x)->b(y) as [(a, [x]), (b, [y])]."""
        out = []
        while node is not None and node.type in ("member_call_expression", "scoped_call_expression"):
            out.append((node_text(node.child_by_field_name("name")), [value(a) for a in arguments(node)], node.child_by_field_name("arguments")))
            node = node.child_by_field_name("object")
        return out[::-1]

    def _attributes(self, f: SourceFile, name: str, args: list, g: Group, node) -> Group:
        if name in ("middleware", "can") and args:
            names = [n for a in args for n in strings(a) or []] if name == "middleware" else ["can:" + (literal(args[0]) or "")]
            return replace(g, guards=(*g.guards, *self._middleware(names)))
        if name == "withoutMiddleware" and args:
            dropped = {n for a in args for n in strings(a) or []}
            return replace(g, guards=tuple(x for x in g.guards if x not in dropped and x.split(":")[0] not in dropped))
        if name == "prefix" and args:
            text = literal(args[0])
            if text is None:
                self.limit(f, node, "a route prefix is computed at run time.")
            return replace(g, prefix=clean_path(g.prefix, text or ""))
        if name == "controller" and args:
            return replace(g, controller=class_name(args[0]) or literal(args[0]) or "")
        return g

    def _route(self, f: SourceFile, node, g: Group) -> None:
        chain = self._chain(node)
        at = next((i for i, (n, _, _) in enumerate(chain) if n.upper() in VERBS or n in (
            "any", "match", "group", "resource", "apiResource", "resources", "apiResources", "view", "redirect", "permanentRedirect",
            "singleton", "apiSingleton", "livewire", "fallback")), None)
        if at is None:
            return
        name, args, where = chain[at]
        for n, a, _ in chain[:at]:
            g = self._attributes(f, n, a, g, node)
        if name == "group":
            if len(args) == 2:  # Route::group(['prefix' => ...], fn)
                for k, v in items(args[0]):
                    g = self._attributes(f, literal(k) or "", [v], g, node)
            inner = args[-1] if args else None
            if inner is not None and inner.type in ("anonymous_function", "anonymous_function_creation_expression"):
                self._statements(f, inner.child_by_field_name("body"), g)
            elif inner is not None:
                self._load(f, inner, g)
            return
        own = Group()
        for n, a, _ in chain[at + 1:]:
            if n != "prefix":
                own = self._attributes(f, n, a, own, node)
        removed = next((a for n, a, _ in chain[at + 1:] if n == "withoutMiddleware"), None)
        if removed:
            g = self._attributes(f, "withoutMiddleware", removed, g, node)
        guards = [*g.guards, *own.guards]
        if name in ("resource", "apiResource"):
            self._resource(f, where, name, args[:2], chain[at + 1:], g, guards)
        elif name in ("resources", "apiResources"):
            for k, v in items(args[0]) if args else ():
                self._resource(f, where, name[:-1], [k, v], chain[at + 1:], g, guards)
        elif name in ("singleton", "apiSingleton", "livewire"):
            self.limit(f, node, f"Route::{name} is not extracted.")
        elif name != "fallback":
            methods: list[str | None] = [None] if name == "any" else ["GET"] if name in ("view", "redirect", "permanentRedirect") else [name.upper()]
            if name == "match" and args:
                methods, args = [m.upper() for m in strings(args[0]) or []] or [None], args[1:]
            path = literal(args[0]) if args else None
            if path is None:
                self.limit(f, node, "a route path is computed at run time.")
                return
            handler, checks = self._target(f, args[1] if len(args) > 1 and name not in ("view", "redirect", "permanentRedirect") else None, g)
            for m in methods:
                self.add_route(f, where, m, optional(clean_path(g.prefix, path)), framework="Laravel", handler=handler, auth=[*guards, *checks])

    def _target(self, f: SourceFile, node, g: Group) -> tuple[str | None, list[str]]:
        if node is None:
            return None, []
        if cls := class_name(node):
            return self._action(f, cls, "__invoke")
        if node.type == "array_creation_expression" and len(pair := [v for _, v in items(node)]) == 2:
            return self._action(f, class_name(pair[0]) or "", literal(pair[1]) or "")
        if text := literal(node):
            cls, _, method = text.rpartition("@")
            return self._action(f, cls or g.controller, method)
        return None, self._inline(node)

    def _resource(self, f: SourceFile, where, kind: str, args: list, after: list, g: Group, guards: list[str]) -> None:
        name, cls = literal(args[0]) if args else None, class_name(args[1]) if len(args) > 1 else None
        if name is None:
            self.limit(f, where, "a resource name is computed at run time.")
            return
        actions = {k: v for k, v in _RESOURCE.items() if kind == "resource" or k not in ("create", "edit")}
        for n, a, _ in after:
            chosen = set(strings(a[0]) or []) if a and n in ("only", "except") else set()
            if n == "only":
                actions = {k: v for k, v in actions.items() if k in chosen}
            elif n == "except":
                actions = {k: v for k, v in actions.items() if k not in chosen}

        def param(part: str) -> str:
            part = part.strip("/").rsplit("/", 1)[-1].replace("-", "_")
            return "{" + (part[:-3] + "y" if part.endswith("ies") else part.removesuffix("s")) + "}"

        *parents, own = name.split(".")
        base = "/".join(f"{p}/{param(p)}" for p in parents) + ("/" if parents else "") + own
        for action, (verb, suffix) in actions.items():
            handler, checks = self._action(f, cls or "", action)
            for m in ("PUT", "PATCH") if verb == "PUT" else (verb,):
                self.add_route(f, where, m, clean_path(g.prefix, base + suffix.replace("{}", param(own))), framework="Laravel",
                               handler=handler, auth=[*guards, *checks])

    # ---------------------------------------------------------------- Symfony
    def _marks(self, node) -> list[tuple[str, dict]]:
        """PHP attributes, or the older docblock annotations, as (name, {argument: node or text})."""
        out = []
        for a in descend(node.child_by_field_name("attributes"), "attribute"):
            args, position = {}, 0
            for x in arguments(a):
                key = x.child_by_field_name("name")
                args[node_text(key) if key is not None else position] = value(x)
                position += key is None
            out.append((node_text(a.named_children[0]).rsplit("\\", 1)[-1], args))
        doc = node.prev_named_sibling
        if doc is not None and doc.type == "comment" and "@" in node_text(doc):
            text = node_text(doc)
            for m in re.finditer(r"@(?:\w+\\)*(\w+)[ \t]*(\()?", text):
                body = text[m.end():_balanced(text, m.end() - 1)] if m[2] else ""
                body = re.sub(r"\n\s*\*", " ", body)
                args = {k: v for k, v in re.findall(r"(\w+)\s*=\s*(\{[^}]*\}|\"[^\"]*\"|[\w\\:]+)", body)}
                if p := re.match(r"\s*\"([^\"]*)\"", body):
                    args[0] = f'"{p[1]}"'
                out.append((m[1], args))
        return out

    @staticmethod
    def _plain(v) -> str | None:
        return v.strip('"') if isinstance(v, str) else literal(v)

    def _symfony(self) -> None:
        if "symfony/" not in self.composer and not any("Routing\\" in m for f in self.files for m in f.modules):
            return
        self.access = self._access_control()
        mount = self._routes_yaml()
        for f in self.files:
            for c in descend(f.tree.root_node, "class_declaration"):
                marks = self._marks(c)
                on_class = next((a for n, a in marks if n == "Route"), None)
                granted = self._granted(marks)
                own = [(m, x) for m in named(c.child_by_field_name("body"), "method_declaration") for x in [self._marks(m)]
                       if any(n == "Route" for n, _ in x)]
                if on_class is None and not own:
                    continue
                prefix = ""
                if on_class is not None and own:
                    prefix = self._plain(on_class.get(0, on_class.get("path")) or '""')
                    if prefix is None:
                        self.limit(f, c, "a route prefix is not a single constant.")
                elif not own and (invoke := self._method(c, "__invoke")):
                    own = [(invoke, marks)]
                    granted = []
                for m, x in own:
                    for n, args in x:
                        if n == "Route":
                            self._symfony_route(f, m, args, clean_path(mount, prefix or ""), [*granted, *self._granted(x)])

    def _symfony_route(self, f: SourceFile, m, args: dict, prefix: str, granted: list[str]) -> None:
        path = self._plain(args.get(0, args.get("path")) or '""')
        if path is None:
            self.limit(f, m, "a route path is not a single constant.")
            return
        given = args.get("methods")
        methods = re.findall(r"\w+", given.upper()) if isinstance(given, str) else strings(given) or [None]
        full = optional(clean_path(prefix, re.sub(r"\{!?(\w+)(?:<[^>]*>)?\??[^}]*\}", r"{\1}", path)))
        name = node_text(m.child_by_field_name("name"))
        for verb in methods:
            verb = verb.upper() if verb else None
            self.add_route(f, m, verb, full, framework="Symfony", handler=self.symbol_id(f, m, name), symbol=name,
                           auth=[*granted, *self._inline(m), *self._configured(verb, full)])

    def _granted(self, marks) -> list[str]:
        return [f"IsGranted({self._plain(a.get(0, a.get('attribute')) or '') or ''})" if n == "IsGranted" else "Security"
                for n, a in marks if n in ("IsGranted", "Security")]

    def _yaml(self, suffix: str) -> dict:
        for path, f in self.repo.files.items():
            if path.endswith(suffix):
                try:
                    doc = yaml.safe_load(f.text)
                    return doc if isinstance(doc, dict) else {}
                except yaml.YAMLError:
                    self.repo.note(f"{path} could not be read, so its routing or access rules were not applied.")
        return {}

    def _access_control(self) -> list[tuple[re.Pattern, list[str], list[str]]]:
        out = []
        rules = (self._yaml("config/packages/security.yaml").get("security") or {}).get("access_control") or []
        for r in rules if isinstance(rules, list) else ():
            if not isinstance(r, dict) or not isinstance(r.get("path"), str) or r.keys() - {"path", "roles", "methods"}:
                self.repo.note("A Symfony access rule uses conditions that are not evaluated.")
                continue
            roles = r.get("roles") or []
            methods = r.get("methods") or []
            try:
                out.append((re.compile(r["path"]), [roles] if isinstance(roles, str) else list(map(str, roles)),
                            [str(m).upper() for m in ([methods] if isinstance(methods, str) else methods)]))
            except re.error:
                self.repo.note("A Symfony access rule has a pattern that could not be read.")
        return out

    def _configured(self, method: str | None, path: str) -> list[str]:
        for rx, roles, methods in self.access:
            if rx.search(path) and (not methods or method in methods):
                needed = [r for r in roles if r not in ("PUBLIC_ACCESS", "IS_AUTHENTICATED_ANONYMOUSLY")]
                return [f"access_control({', '.join(needed)})"] if needed else []
        return []

    def _routes_yaml(self) -> str:
        """Routes written in YAML, and the prefix that the attribute routes are mounted under."""
        doc, prefixes = self._yaml("config/routes.yaml"), set()
        file = next((f for p, f in self.repo.files.items() if p.endswith("config/routes.yaml")), None)
        for entry in doc.values():
            if not isinstance(entry, dict):
                continue
            if entry.get("type") in ("attribute", "annotation"):
                prefixes.add(entry["prefix"] if isinstance(entry.get("prefix"), str) else "")
            elif isinstance(entry.get("path"), str) and isinstance(entry.get("controller"), str):
                cls, _, method = entry["controller"].partition("::")
                handler, checks = self._action(file, cls, method or "__invoke")
                line = file.text[:max(file.text.find(entry["controller"]), 0)].count("\n") + 1
                methods = entry.get("methods") or [None]
                for m in [methods] if isinstance(methods, str) else methods:
                    path = optional(clean_path(re.sub(r"\{(\w+)<[^>]*>", r"{\1", entry["path"])))
                    self.add_route(file, _Line(line - 1), m and str(m).upper(), path, framework="Symfony", handler=handler,
                                   auth=[*checks, *self._configured(m, path)])
        if len(prefixes) > 1:
            self.repo.note("Symfony controllers are mounted under several prefixes, so routes are shown without them.")
        return prefixes.pop() if len(prefixes) == 1 else ""

    # ---------------------------------------------------------------- models
    def _migrations(self) -> dict[str, tuple]:
        """{table: (fields, related tables, reference)} from Schema::create and Schema::table."""
        out: dict[str, tuple] = {}
        for f in sorted(self.files, key=lambda f: f.path):
            if "Schema::" not in f.text:
                continue
            for c in descend(self._up(f), "scoped_call_expression"):
                args = [value(a) for a in arguments(c)]
                if node_text(c.child_by_field_name("scope")) != "Schema" or node_text(c.child_by_field_name("name")) not in ("create", "table") or len(args) < 2:
                    continue
                table = literal(args[0])
                if table is None:
                    self.limit(f, c, "a table name in a migration is computed.")
                    continue
                fields, relations, _ = out.setdefault(table, ([], [], self.ref(f, c, table)))
                for s in descend(args[1], "expression_statement"):
                    self._column(s, fields, relations)
        return out

    def _up(self, f: SourceFile):
        return next((m for m in descend(f.tree.root_node, "method_declaration") if node_text(m.child_by_field_name("name")) == "up"), f.tree.root_node)

    def _column(self, statement, fields: list, relations: list) -> None:
        chain = self._chain(statement.named_children[0]) if statement.named_children else []
        if not chain:
            return
        (kind, args, _), rest = chain[0], {n: a for n, a, _ in chain[1:]}
        name = literal(args[0]) if args else None
        if kind in ("id", "bigIncrements", "increments"):
            fields.append({"name": name or "id", "type": kind, "primary_key": True})
        elif kind == "timestamps":
            fields += [{"name": n, "type": "timestamp", "nullable": True} for n in ("created_at", "updated_at")]
        elif kind == "softDeletes":
            fields.append({"name": "deleted_at", "type": "timestamp", "nullable": True})
        elif kind == "foreign" and "on" in rest and rest["on"]:
            other = literal(rest["on"][0])
            relations.append(other or "")
            for x in fields:
                if x["name"] == name:
                    x["foreign_key"] = other
        elif kind == "dropColumn":
            gone = set(strings(args[0]) or []) if args else set()
            fields[:] = [x for x in fields if x["name"] not in gone]
        elif name and not re.match(r"(drop|rename|index|unique|primary|foreign$|fullText|spatialIndex)", kind):
            info = {"name": name, "type": kind, "nullable": "nullable" in rest}
            if "unique" in rest:
                info["unique"] = True
            if len(args) > 1 and kind in ("string", "char") and node_text(args[1]).isdigit():
                info["max_length"] = int(node_text(args[1]))
            if "constrained" in rest:
                explicit = literal(rest["constrained"][0]) if rest["constrained"] else None
                info["foreign_key"] = explicit or re.sub(r"_id$", "", name) + "s"
                relations.append(info["foreign_key"])
            fields[:] = [x for x in fields if x["name"] != name] + [info]

    @staticmethod
    def _properties(c) -> dict[str, object]:
        return {node_text(e.child_by_field_name("name")).lstrip("$"): e.child_by_field_name("default_value")
                for p in named(c.child_by_field_name("body"), "property_declaration") for e in named(p, "property_element")}

    def _eloquent(self, f: SourceFile, c, tables: dict) -> None:
        base = re.findall(r"\w+", node_text(next(iter(named(c, "base_clause")), None)))
        eloquent = any(m.startswith("Illuminate\\Database\\Eloquent") or m.startswith("Illuminate\\Foundation\\Auth") for m in f.modules)
        if not base or base[-1] not in ("Model", "Authenticatable", "Pivot") or not eloquent:
            return
        name, own = node_text(c.child_by_field_name("name")), self._properties(c)
        table = literal(own.get("table"))
        if table is None:  # the framework derives it from the class name; accept that only when such a table exists
            snake = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()
            table = next((t for t in (snake + "s", re.sub(r"y$", "ies", snake), snake + "es", snake) if t in tables), None)
        relations = [cls for m in named(c.child_by_field_name("body"), "method_declaration")
                     for call in descend(m, "member_call_expression") if re.fullmatch(_ELOQUENT, node_text(call.child_by_field_name("name")))
                     for a in arguments(call)[:1] if (cls := class_name(value(a)))]
        if table in tables:
            fields = tables[table][0]
        else:
            casts = {literal(k): literal(v) or class_name(v) or "" for k, v in items(own.get("casts")) if literal(k)}
            fields = [{"name": n, "type": casts.get(n, "")} for n in strings(own.get("fillable")) or []]
        self.models.append(ModelInfo(name=name, table=table, fields=fields, relationships=sorted(set(relations)), ref=self.ref(f, c, name)))

    def _doctrine(self, f: SourceFile, c) -> None:
        marks = dict(self._marks(c))
        if "Entity" not in marks or not any("Doctrine\\ORM" in m for m in f.modules):
            return
        name, fields, relations = node_text(c.child_by_field_name("name")), [], []
        for p in named(c.child_by_field_name("body"), "property_declaration"):
            own = dict(self._marks(p))
            kind = node_text(p.child_by_field_name("type"))
            for e in named(p, "property_element"):
                prop = node_text(e.child_by_field_name("name")).lstrip("$")
                if relation := next((own[k] for k in ("ManyToOne", "OneToMany", "OneToOne", "ManyToMany") if k in own), None):
                    target = relation.get("targetEntity")
                    named_class = class_name(target) if target is not None and not isinstance(target, str) else \
                        re.sub(r"::class$", "", target.strip('"')).rsplit("\\", 1)[-1] if target else kind.lstrip("?")
                    if named_class and named_class != "Collection":
                        relations.append(named_class)
                elif "Column" in own:
                    args = {k: v if isinstance(v, str) else node_text(v) for k, v in own["Column"].items()}
                    info = {"name": args.get("name", prop).strip("'\""), "type": args.get("type", kind).strip("'\"?"),
                            "nullable": args.get("nullable", "").lower() == "true"}
                    if "Id" in own:
                        info["primary_key"] = True
                    if args.get("unique", "").lower() == "true":
                        info["unique"] = True
                    if args.get("length", "").isdigit():
                        info["max_length"] = int(args["length"])
                    fields.append(info)
        table = marks.get("Table", {}).get("name")
        self.models.append(ModelInfo(name=name, table=self._plain(table) if table is not None else None, fields=fields,
                                     relationships=sorted(set(relations)), ref=self.ref(f, c, name)))

    # ---------------------------------------------------------------- tests
    def _tests(self, f: SourceFile) -> None:
        if not re.search(r"(^|/)tests?/|Test\.php$", f.path):
            return
        found = []
        for c in descend(f.tree.root_node, "class_declaration"):
            if not re.search(r"Test(Case)?\b", node_text(next(iter(named(c, "base_clause")), None))):
                continue
            for m in named(c.child_by_field_name("body"), "method_declaration"):
                name = node_text(m.child_by_field_name("name"))
                if name.startswith("test") or any(n in ("Test", "test") for n, _ in self._marks(m)):
                    found.append((f"{node_text(c.child_by_field_name('name'))}.{name}", m))
        for c in descend(f.tree.root_node, "function_call_expression"):  # Pest
            args = [value(a) for a in arguments(c)]
            if node_text(c.child_by_field_name("function")) in ("it", "test") and len(args) > 1 and (title := literal(args[0])):
                found.append((title, c))
        for name, node in found:
            covers = []
            for c in descend(node, "member_call_expression", "function_call_expression"):
                call, args = node_text(c.child_by_field_name("name") or c.child_by_field_name("function")), [value(a) for a in arguments(c)]
                texts = [literal(a) for a in args[:2]]
                if m := re.fullmatch(r"(get|post|put|patch|delete)(Json)?", call):
                    if texts and texts[0] and texts[0].startswith("/"):
                        covers.append(f"{m[1].upper()} {texts[0].split('?')[0]}")
                elif call in ("request", "json", "jsonRequest") and len(texts) == 2 and None not in texts and texts[1].startswith("/"):
                    covers.append(f"{texts[0].upper()} {texts[1].split('?')[0]}")
            kind = "integration" if covers or re.search(r"\b(WebTestCase|KernelTestCase)\b|/Feature/", f.text + f.path) else "unit"
            if self.uses(f, "Laravel\\Dusk", "Symfony\\Component\\Panther"):
                kind = "e2e"
            self.tests.append(TestInfo(name=name, kind=kind, ref=self.ref(f, node, name), covers=sorted(unique(covers))))


class _Line:
    """Stands in for a syntax node where only the line is known."""

    def __init__(self, row: int):
        self.start_point = self.end_point = (row, 0)
