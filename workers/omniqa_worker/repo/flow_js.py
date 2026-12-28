"""Data flow in JavaScript and TypeScript: Express, Koa, Hono, Next.js, NestJS and the browser's own address."""

import re
from collections.abc import Callable

from omniqa_contracts.discovery import SourceRef

from .flow import SQL, Report, Taint, joined, merge
from .index import SourceFile, callee_name, node_text, string_value
from .js_code import _TEST, JsCode

FUNCTIONS = {"arrow_function", "function_expression", "function", "function_declaration", "generator_function_declaration",
             "generator_function", "method_definition"}
_REQUEST = re.compile(r"^(?:this\.)?(?:(?:req|request)\.(?:query|params|body|headers|cookies|files?|url|originalUrl|path|hostname|get|header|param|"
                      r"json|text|formData|nextUrl|rawBody)|(?:ctx|context)\.(?:query|params|request\.(?:body|query|url)|req\.(?:query|param|json|"
                      r"text|header|parseBody)|cookies)|c\.req\.(?:query|param|json|text|header|parseBody|queries))(?![\w$])")
_BROWSER = re.compile(r"^(?:window\.|document\.)?location\.(?:search|hash|href)(?![\w$])|^document\.(?:referrer|URL)(?![\w$])|^window\.name$")
_REQUEST_NAMES = {"req", "request", "ctx", "context", "c"}
_NEST = re.compile(r"^@(Query|Param|Body|Headers|UploadedFile)\b")
_TYPED = re.compile(r"^:?\s*(number|boolean|bigint|Date)\b(?!\s*\|\s*string)|Parse(Int|UUID|Float|Bool|Enum|Date)Pipe")
_CLEAN = {"Number", "parseInt", "parseFloat", "Boolean", "BigInt", "Number.parseInt", "Number.parseFloat", "isNaN", "Date", "createHash", "hash"}
_PASS = {"String", "decodeURIComponent", "decodeURI", "encodeURI", "path.join", "path.resolve", "path.normalize", "join", "resolve", "JSON.parse",
         "JSON.stringify", "Buffer.from", "util.format", "format", "Object.assign", "Object.values", "Object.entries", "Array.from",
         "structuredClone", "URL", "URLSearchParams", "atob", "unescape", "Promise.resolve", "querystring.parse", "url.parse", "parse"}
_STOP = {"length", "includes", "startsWith", "endsWith", "indexOf", "test", "has", "some", "every", "charCodeAt", "localeCompare", "size"}
_DATABASE = re.compile(r"(?i)(db|database|conn|connection|pool|client|sql|knex|sequelize|pg|mysql|sqlite|trx|tx|manager|repository|prisma)\w*$")
_READS = re.compile(r"^(readFile|writeFile|appendFile|unlink|rm|rmdir|readdir|createReadStream|createWriteStream|copyFile|rename|mkdir|open|truncate|"
                    r"readJson|outputFile|remove)(Sync)?$")
_LOGIC = {"||", "??", "&&"}


def analyze(js: JsCode, report: Report, check: Callable[[], None] = lambda: None) -> None:
    for f in js.files:
        if _TEST.search(f.path):
            continue
        check()
        try:
            _Walk(js, report, f).block(f.tree.root_node, {})
        except RecursionError:
            js.repo.note(f"{f.path}: the data flow was not followed, because the code is nested too deeply.")


def _args(call) -> list:
    a = call.child_by_field_name("arguments")  # a template string in a tagged template, which binds its values
    return [c for c in a.named_children if c.type != "comment"] if a is not None and a.type == "arguments" else []


def _name(node) -> str:
    return re.sub(r"\s|\?(?=\.)|!(?=\.)", "", node_text(node))


class _Walk:
    def __init__(self, js: JsCode, report: Report, f: SourceFile, through: str | None = None, span: tuple[int, int] = (0, 0)):
        self.js, self.report, self.f, self.through, self.span = js, report, f, through, span
        self.checked: set[str] = set()
        self.requests: set[str] = set()  # names of parameters that hold the request
        self.returned: list[Taint | None] = []
        self.depth = 0

    def _ref(self, n) -> SourceRef:
        line, end = n.start_point[0] + 1, n.end_point[0] + 1
        return SourceRef(path=self.f.path, line_start=line, line_end=end, excerpt=self.f.lines(line, end))

    def _sink(self, kind: str, taint: Taint | None, n, sink: str) -> None:
        if self.through and taint and taint.ref.path == self.f.path and self.span[0] <= taint.ref.line_start <= self.span[1]:
            return  # its own input: found when that function is read by itself
        self.report.add(kind, taint, self.f, n.start_point[0] + 1, n.end_point[0] + 1, self.checked, sink, self.through)

    # ---------------------------------------------------------------- functions
    def function(self, fn, env: dict, first: Taint | None = None, bound: dict | None = None) -> None:
        """Reads the body with the variables that are visible there. `first` is the first argument, when it is known."""
        env, before, requests = dict(env), set(self.checked), set(self.requests)
        for i, p in enumerate(self.parameters(fn)):
            pattern = p.child_by_field_name("pattern") or (p.child_by_field_name("left") if p.type == "assignment_pattern" else p)
            text = node_text(p)
            for name in _bound(pattern):
                env.pop(name, None)
                self.requests.discard(name)
            name = node_text(pattern)
            if bound is not None:
                if i in bound and not _TYPED.search(node_text(p.child_by_field_name("type"))):
                    self.bind(pattern, bound[i], env)
            elif _NEST.match(text):
                if not _TYPED.search(node_text(p.child_by_field_name("type"))) and not _TYPED.search(text):
                    env[name] = Taint(f"parameter `{name}`", self._ref(p), names=frozenset({name}))
            elif i == 0 and first:
                self.bind(pattern, first, env)
            elif name in _REQUEST_NAMES:
                self.requests.add(name)
            elif pattern.type == "object_pattern" and i == 0:  # ({ query, body }, res) => ...
                keys = set(_bound(pattern))
                if keys & {"query", "body", "params", "headers"} and (len(self.parameters(fn)) > 1 or "request" in keys):
                    for k in keys & {"query", "body", "params", "headers", "cookies"}:
                        env[k] = Taint(k, self._ref(p), names=frozenset({k}))
        body = fn.child_by_field_name("body")
        if body is not None:
            if body.type == "statement_block":
                self.block(body, env)
            else:
                self.returned.append(self.value(body, env))
        self.checked, self.requests = before, requests

    @staticmethod
    def parameters(fn) -> list:
        ps = fn.child_by_field_name("parameters")
        single = fn.child_by_field_name("parameter")
        return [p for p in ps.named_children if p.type != "comment"] if ps is not None else [single] if single is not None else []

    def bind(self, pattern, t: Taint | None, env: dict, source=None) -> None:
        kind = pattern.type
        if kind in ("identifier", "shorthand_property_identifier_pattern", "member_expression"):
            name = _name(pattern)
            env.pop(name, None)
            if t:
                env[name] = t.named(name)
        elif kind in ("object_pattern", "array_pattern"):
            for c in pattern.named_children:
                if c.type == "pair_pattern":
                    self.bind(c.child_by_field_name("value"), t, env)
                elif c.type in ("object_assignment_pattern", "assignment_pattern"):
                    self.bind(c.child_by_field_name("left"), t, env)
                elif c.type == "rest_pattern":
                    self.bind(c.named_children[0], t, env)
                else:
                    self.bind(c, t, env)
        elif kind == "assignment_pattern":
            self.bind(pattern.child_by_field_name("left"), t, env)
        elif kind == "subscript_expression" and t:
            name = _name(pattern.child_by_field_name("object"))
            env[name] = merge([env.get(name), t.named(name)])

    # ---------------------------------------------------------------- statements
    def block(self, node, env: dict) -> None:
        for s in node.named_children:
            self.statement(s, env)

    def statement(self, s, env: dict) -> None:
        t = s.type
        if t in ("function_declaration", "generator_function_declaration", "method_definition"):
            if self.through is None:
                self.function(s, env)
        elif t in ("lexical_declaration", "variable_declaration"):
            for d in s.named_children:
                v = d.child_by_field_name("value") if d.type == "variable_declarator" else None
                if v is not None:
                    self.bind(d.child_by_field_name("name"), self.value(v, env), env, v)
        elif t == "return_statement":
            self.returned.append(self.value(s.named_children[0], env) if s.named_children else None)
        elif t == "if_statement":
            test, body, other = (s.child_by_field_name(x) for x in ("condition", "consequence", "alternative"))
            names = self._compared(test, env)
            self.value(test, env)
            before = set(self.checked)
            self.checked |= names
            branches = [dict(env), dict(env)]
            for b, e in ((body, branches[0]), (other, branches[1])):
                if b is not None:
                    (self.block if b.type in ("statement_block", "else_clause") else self.statement)(b, e)
            if not (_leaves(body) or _leaves(other)):
                self.checked = before
            self._join(env, branches)
        elif t in ("for_in_statement", "for_statement", "while_statement", "do_statement"):
            if t == "for_in_statement":
                self.bind(s.child_by_field_name("left"), self.value(s.child_by_field_name("right"), env), env)
            body = s.child_by_field_name("body")
            for c in s.named_children:
                if c != body and t != "for_in_statement":
                    self.statement(c, env)
            for _ in range(2):
                (self.block if body.type == "statement_block" else self.statement)(body, env)
        elif t == "try_statement":
            branches = []
            for c in s.named_children:
                branches.append(dict(env))
                self.block(c if c.type == "statement_block" else c.child_by_field_name("body") or c, branches[-1])
            self._join(env, branches)
        elif t in ("switch_statement", "switch_body", "switch_case", "switch_default", "statement_block", "labeled_statement", "class_body",
                   "expression_statement", "export_statement", "class_declaration", "class", "throw_statement", "else_clause", "program",
                   "abstract_class_declaration", "internal_module", "module"):
            if t in ("class_body", "class_declaration", "class") and self.through is not None:
                return
            self.block(s, env)
        elif t not in ("import_statement", "comment", "interface_declaration", "type_alias_declaration", "decorator"):
            self.value(s, env)

    @staticmethod
    def _join(env: dict, branches: list[dict]) -> None:
        merged = {k: merge(b.get(k) for b in branches) for k in {k for b in branches for k in b}}
        env.clear()
        env.update({k: v for k, v in merged.items() if v})

    def _compared(self, test, env: dict) -> set[str]:
        """Names in a comparison or a call. `if (name)` alone checks nothing."""
        out: set[str] = set()
        stack = [(test, False)]
        while stack:
            n, inside = stack.pop()
            if n.type == "binary_expression" and node_text(n.child_by_field_name("operator")) not in _LOGIC:
                inside = not re.search(r"\b(null|undefined)\b|''|\"\"", node_text(n)) or inside
            elif n.type == "call_expression":
                inside = True
            if inside and (t := env.get(_name(n)) if n.type in ("identifier", "member_expression") else None) or inside and (t := self._source(n)):
                out |= t.names | {t.label}
            stack += [(c, inside) for c in n.named_children]
        return out

    # ---------------------------------------------------------------- expressions
    def _source(self, n) -> Taint | None:
        if n.type not in ("member_expression", "call_expression", "subscript_expression"):
            return None
        name = _name(n)
        if len(name) > 200:
            return None
        if _BROWSER.match(name) or _REQUEST.match(name) and (name.split(".")[0] in self.requests or name.startswith("this.")):
            return Taint(name[:80], self._ref(n))
        return None

    def value(self, n, env: dict) -> Taint | None:
        self.depth += 1
        try:
            return self._value(n, env)
        finally:
            self.depth -= 1

    def _value(self, n, env: dict) -> Taint | None:
        if n is None:
            return None
        t = n.type
        if t in ("identifier", "shorthand_property_identifier"):
            return env.get(node_text(n))
        if t in ("string", "number", "regex", "true", "false", "null", "undefined", "this", "comment", "type_annotation", "jsx_text"):
            return None
        if t in ("call_expression", "new_expression"):
            return self._call(n, env)
        if t in ("member_expression", "subscript_expression"):
            if (name := _name(n)) in env:
                return env[name]
            if t == "subscript_expression":
                self.value(n.child_by_field_name("index"), env)
            if source := self._source(n):
                return None if node_text(n.child_by_field_name("property")) in _STOP else source
            base = self.value(n.child_by_field_name("object"), env)
            return None if node_text(n.child_by_field_name("property")) in _STOP else base
        if t == "template_string":
            return joined(self._template(n, env))
        if t == "binary_expression":
            left, right, op = n.child_by_field_name("left"), n.child_by_field_name("right"), node_text(n.child_by_field_name("operator"))
            a, b = self.value(left, env), self.value(right, env)
            if op == "+":
                return joined([_literal(left) or a, _literal(right) or b])
            return (b if op == "&&" else merge([a, b])) if op in _LOGIC else None
        if t == "ternary_expression":
            test = n.child_by_field_name("condition")
            names = self._compared(test, env)
            self.value(test, env)
            out = merge([self.value(n.child_by_field_name(x), env) for x in ("consequence", "alternative")])
            if out and names & (out.names | {out.label}):
                self.checked |= names
            return out
        if t in ("assignment_expression", "augmented_assignment_expression"):
            left, right = n.child_by_field_name("left"), n.child_by_field_name("right")
            v = self.value(right, env)
            name = _name(left)
            if name.endswith((".innerHTML", ".outerHTML")):
                self._sink("html", v, n, name.rsplit(".", 1)[-1])
            elif re.fullmatch(r"(ctx|context)\.body", name) and v and "<" in v.text:
                self._sink("html", v, n, name)
            elif re.fullmatch(r"(window\.|document\.)?location(\.href)?", name):
                self._sink("redirect", v, n, name)
            if t.startswith("augmented"):
                v = joined([env.get(name), _literal(right) or v])
            self.bind(left, v, env, right)
            return v
        if t in FUNCTIONS:
            if self.through is None or self.depth > 1:
                self.nested(n, env)
            return None
        if t == "object":
            out = []
            for c in n.named_children:
                if c.type == "pair":
                    v = self.value(c.child_by_field_name("value"), env)
                    if node_text(c.child_by_field_name("key")) == "__html":
                        self._sink("html", v, c, "dangerouslySetInnerHTML")
                    out.append(v)
                else:
                    out.append(self.value(c, env))
            return merge(out)
        if t in ("unary_expression", "update_expression"):
            self.value(n.child_by_field_name("argument"), env)
            return None
        if t in ("await_expression", "parenthesized_expression", "spread_element", "as_expression", "satisfies_expression",
                 "non_null_expression", "yield_expression", "expression_statement"):
            return self.value(n.named_children[0], env) if n.named_children else None
        if t == "sequence_expression":
            return [self.value(c, env) for c in n.named_children][-1]
        if t == "array":
            return merge([self.value(c, env) for c in n.named_children])
        for c in n.named_children:  # JSX escapes its values; look only for calls inside it
            self.value(c, env)
        return None

    def nested(self, fn, env: dict, first: Taint | None = None) -> Taint | None:
        """A function inside another one. Its return values are not the outer function's."""
        outer, self.returned = self.returned, []
        self.function(fn, env, first)
        out, self.returned = merge(self.returned), outer
        return out

    def _template(self, n, env: dict) -> list[str | Taint | None]:
        out, at, raw = [], n.start_byte + 1, self.f.data
        for c in n.named_children:
            if c.type == "template_substitution":
                out += [raw[at:c.start_byte].decode("utf-8", "replace") or None, self.value(c.named_children[0] if c.named_children else None, env)]
                at = c.end_byte
        out.append(raw[at:n.end_byte - 1].decode("utf-8", "replace") or None)
        return out[1:] if out and out[0] is None else out

    def _call(self, n, env: dict) -> Taint | None:
        fn = n.child_by_field_name("function") or n.child_by_field_name("constructor")
        raw = _name(fn)
        name = callee_name(fn) or ""
        last = name.split(".")[-1]
        nodes = _args(n)
        base = self.value(fn.child_by_field_name("object"), env) if fn.type == "member_expression" else self.value(fn, env) \
            if fn.type in FUNCTIONS | {"parenthesized_expression", "call_expression"} else None
        # A callback on a tainted list gets its entries: ids.map((id) => ...)
        args = [self.nested(a, env, base if last in ("map", "forEach", "filter", "flatMap", "then", "find", "reduce") else None)
                if a.type in FUNCTIONS else self.value(a, env) for a in nodes]
        self._sinks(n, name, last, nodes, args, env)
        if source := self._source(n):
            return source
        if name in _CLEAN or last in _STOP or last == "createHash":
            return None
        first = args[0] if args else None
        if name == "encodeURIComponent":
            return first.cleaned("html", "redirect") if first else None
        if last == "basename":
            return first.cleaned("file") if first else None
        if re.search(r"(?i)sanitize|escapeHtml|^escape$|htmlEscape|purify|^encode$|^he\.", name):
            return first.cleaned("html") if first else None
        if re.search(r"(?i)^(shellescape|shellQuote|shell-quote.*|quote)$", last):
            return first.cleaned("shell") if first else None
        if last in ("escapeId", "escapeLiteral", "escapeIdentifier") or last == "escape" and _DATABASE.search(name.rpartition(".")[0]):
            return first.cleaned("sql") if first else None
        if fn.type in ("identifier", "member_expression") and (hit := self._target(name)):
            return self._enter(*hit, args, name)
        if name in _PASS:
            return joined([_literal(nodes[0]), merge(args[1:])]) if nodes and _literal(nodes[0]) else merge(args)
        if base and fn.type == "member_expression":  # value.trim(), list.join(",")
            literal = [a for a in args if a] if last in ("concat", "replace", "replaceAll") else []
            return merge([base, *literal]) if last != "then" or not args else args[0]
        if fn.type == "member_expression" and last in ("concat", "join") and (lead := _literal(fn.child_by_field_name("object"))):
            return joined([lead, merge(args)])
        if fn.type == "member_expression" and last == "join" and raw.startswith("["):
            return merge(args)
        return None

    def _target(self, name: str) -> tuple[SourceFile, object] | None:
        """The repository's own function behind a call, when it is certain."""
        head, _, rest = name.partition(".")
        if head == "this" or not name:
            return None
        sid = self.js._symbol(self.f, name)
        if not sid:
            return None
        f = self.js.repo.files[sid.split("::", 1)[0]]
        s = next((s for s in f.symbols if s.id == sid), None)
        if s is None or s.kind == "class" or f.tree is None:
            return None
        stack = [f.tree.root_node]
        while stack:
            n = stack.pop()
            if n.type in FUNCTIONS and n.start_point[0] + 1 >= s.ref.line_start and n.end_point[0] + 1 <= (s.ref.line_end or 0):
                return f, n
            stack += [c for c in reversed(n.named_children) if c.start_point[0] + 1 <= (s.ref.line_end or 0) and c.end_point[0] + 1 >= s.ref.line_start]
        return None

    def _enter(self, f: SourceFile, fn, args: list, name: str) -> Taint | None:
        if self.through is not None or not any(args) and not self.requests:  # one call deep
            return None
        w = _Walk(self.js, self.report, f, name, (fn.start_point[0] + 1, fn.end_point[0] + 1))
        w.checked = set(self.checked)
        w.function(fn, {}, bound={i: t.named(name) for i, t in enumerate(args) if t})
        return merge(w.returned)

    def _sinks(self, n, name: str, last: str, nodes: list, args: list, env: dict) -> None:
        first = args[0] if args else None
        receiver = name.rpartition(".")[0]
        if n.type == "new_expression":
            if name == "Function":
                self._sink("code", merge(args), n, "new Function()")
            return
        query = first
        if nodes and nodes[0].type == "object":  # { text: "...", values: [...] }
            pairs = {node_text(c.child_by_field_name("key")).strip("'\""): c.child_by_field_name("value") for c in nodes[0].named_children if c.type == "pair"}
            query = next((self.value(pairs[k], env) for k in ("text", "sql") if k in pairs), None)
        if query and (last in ("$queryRawUnsafe", "$executeRawUnsafe") or
                      last in ("query", "execute", "raw", "exec", "all", "get", "run", "each", "prepare", "unsafe", "whereRaw", "literal") and
                      (SQL.search(query.text) or last in ("query", "execute", "raw", "unsafe", "whereRaw") and query.whole and _DATABASE.search(receiver))):
            self._sink("sql", query, n, f"{name}()")
        process = any(m.removeprefix("node:") in ("child_process", "execa", "shelljs", "child-process-promise") for m in self.f.modules)
        options = node_text(nodes[-1]) if nodes and nodes[-1].type == "object" else ""
        if process and (last in ("exec", "execSync", "execAsync", "command") or last in ("spawn", "spawnSync", "execFile") and re.search(r"shell:\s*true", options)):
            self._sink("shell", merge(args[:2]) if last.startswith(("spawn", "execFile")) else first, n, f"{name}()")
        elif process and last in ("spawn", "spawnSync", "execFile") and len(nodes) > 1 and re.search(r"['\"](-c|/c)['\"]", node_text(nodes[1])):
            self._sink("shell", args[1], n, f"{name}()")
        if name == "eval" or re.fullmatch(r"vm\.run\w+", name):
            self._sink("code", first, n, f"{name}()")
        files = any(m.removeprefix("node:") in ("fs", "fs/promises", "fs-extra", "graceful-fs") for m in self.f.modules)
        if files and _READS.match(last) and (receiver == "" or re.search(r"(?i)\b(fs\w*|promises)$", receiver)):
            self._sink("file", first, n, f"{name}()")
        elif last in ("sendFile", "download") and re.search(r"(?i)\b(res|response|reply)\b", receiver) and "root" not in options:
            self._sink("file", first, n, f"{name}()")
        if last == "redirect" and (re.search(r"(?i)\b(res|response|reply|ctx|c|NextResponse)$", receiver) or
                                   not receiver and any("next/" in m or "react-router" in m for m in self.f.modules)):
            strings = [a for a in args if a]
            self._sink("redirect", strings[-1] if strings else None, n, f"{name}()")
        elif re.fullmatch(r"(window\.|document\.)?location\.(assign|replace)", name):
            self._sink("redirect", first, n, f"{name}()")
        if last in ("send", "write", "end", "html") and re.search(r"(?i)\b(res|response|reply|c|ctx)\b", receiver) and first and "<" in first.text:
            self._sink("html", first, n, f"{name}()")
        elif last == "send" and re.search(r"(?i)\bres(ponse)?\b", receiver) and first and first.whole and re.match(r"req(uest)?\.(query|params)\.\w+$", first.label):
            self._sink("html", first, n, f"{name}()")
        elif last == "insertAdjacentHTML":
            self._sink("html", args[1] if len(args) > 1 else None, n, f"{name}()")
        elif name in ("document.write", "document.writeln"):
            self._sink("html", first, n, f"{name}()")


def _literal(n) -> str | None:
    return string_value(n) if n is not None and n.type == "string" else None


def _bound(pattern) -> list[str]:
    if pattern.type in ("identifier", "shorthand_property_identifier_pattern"):
        return [node_text(pattern)]
    if pattern.type == "pair_pattern":
        return _bound(pattern.child_by_field_name("value"))
    if pattern.type in ("object_assignment_pattern", "assignment_pattern"):
        return _bound(pattern.child_by_field_name("left"))
    return [x for c in pattern.named_children for x in _bound(c)] if pattern.type.endswith("_pattern") else []


def _leaves(node) -> bool:
    if node is None:
        return False
    body = node.named_children if node.type in ("statement_block", "else_clause") else [node]
    return any(s.type in ("return_statement", "throw_statement", "continue_statement", "break_statement") or
               s.type == "statement_block" and _leaves(s) for s in body)
