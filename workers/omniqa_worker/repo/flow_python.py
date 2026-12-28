"""Data flow in Python: FastAPI, Flask, Django and Starlette-style request input."""

import ast
import re

from omniqa_contracts.discovery import SourceRef

from .flow import SQL, Report, Taint, joined, merge
from .index import SourceFile
from .python_code import PythonCode, _is_test_file, const, dotted, kwarg

_FN = ast.FunctionDef | ast.AsyncFunctionDef
_REQUEST = re.compile(r"^(self\.)?request\.(args|form|json|values|data|files|cookies|headers|query_params|path_params|GET|POST|"
                      r"FILES|COOKIES|META|body|url|full_path|path|query_string|get_json|get_data|stream)\b")
_TYPED = re.compile(r"^(Optional\[)?(int|float|bool|UUID|uuid\.UUID|UUID[1-8]|(datetime\.)?(date|datetime|time)|Decimal|"
                    r"decimal\.Decimal|(Non|)(Positive|Negative)(Int|Float)|Literal\[.*)(\s*\|\s*None|\])?$")
_INJECTED = re.compile(r"\b(Depends|Security|Request|Response|WebSocket|BackgroundTasks|HTTPConnection)\b")
_CLEAN = {"int", "float", "bool", "len", "uuid.UUID", "UUID", "Decimal", "decimal.Decimal", "hash", "ord", "isinstance",
          "url_for", "reverse", "hashlib.sha256", "generate_password_hash"}
_PARTLY = {"shlex.quote": ("shell",), "quote": ("html", "redirect"), "quote_plus": ("html", "redirect"), "html.escape": ("html",),
           "escape": ("html",), "bleach.clean": ("html",), "nh3.clean": ("html",), "secure_filename": ("file", "shell", "redirect"),
           "basename": ("file",), "get_valid_filename": ("file", "shell", "redirect"), "url_quote": ("html", "redirect")}
_PASS = {"str", "repr", "bytes", "list", "tuple", "set", "dict", "sorted", "reversed", "Path", "PurePath", "join", "format", "dumps",
         "loads", "unquote", "unquote_plus", "normpath", "abspath", "realpath", "expanduser", "urljoin", "f", "cast", "text", "deepcopy",
         "enumerate", "zip", "filter", "map", "next", "iter", "BytesIO", "StringIO", "SafeString"}
_DATABASE = re.compile(r"(?i)(cursor|cur|conn|connection|db|database|session|engine|sqlite\w*|tx|transaction)$")
_FILES = {"open", "io.open", "codecs.open", "os.remove", "os.unlink", "os.rmdir", "os.listdir", "os.rename", "shutil.rmtree", "shutil.copy",
          "shutil.copyfile", "shutil.move", "send_file", "FileResponse", "flask.send_file", "aiofiles.open", "zipfile.ZipFile", "tarfile.open"}
_PATH_METHODS = {"open", "read_text", "read_bytes", "write_text", "write_bytes", "unlink", "rmdir", "iterdir"}
_SUBPROCESS = {"run", "call", "check_call", "check_output", "Popen", "getoutput", "getstatusoutput"}


def analyze(py: PythonCode, report: Report) -> None:
    handlers = {r.handler: r for r in py.routes if r.handler}
    for path, tree in py.trees.items():
        if _is_test_file(path):
            continue
        f = py.repo.files[path]
        try:
            _Walk(py, report, f, handlers).block(tree.body, {})
        except RecursionError:
            py.repo.note(f"{path}: the data flow was not followed, because the code is nested too deeply.")


class _Walk:
    def __init__(self, py: PythonCode, report: Report, f: SourceFile, handlers: dict, *, owner: str = "", through: str | None = None):
        self.py, self.report, self.f, self.handlers, self.owner, self.through = py, report, f, handlers, owner, through
        self.checked: set[str] = set()
        self.returned: list[Taint | None] = []
        self.framework = ""
        self.paths: set[str] = set()
        self.span = (0, 0)  # lines of the function that was entered

    # ---------------------------------------------------------------- functions
    def _child(self, owner: str) -> "_Walk":
        w = _Walk(self.py, self.report, self.f, self.handlers, owner=owner, through=self.through)
        w.checked = set(self.checked)
        return w

    def function(self, fn, env: dict) -> None:
        name = f"{self.owner}{fn.name}"
        w = self._child(f"{name}.")
        env = dict(env)
        route = self.handlers.get(f"{self.f.path}::{name}")
        for a in _parameters(fn):
            env.pop(a.arg, None)
        if route is not None:
            w.framework = route.framework
            defaults = _defaults(fn)
            for a in _parameters(fn):
                kind = ast.unparse(a.annotation) if a.annotation else ""
                default = ast.unparse(defaults[a.arg]) if a.arg in defaults else ""
                if a.arg in ("self", "cls", "request") or _INJECTED.search(kind + default) or _TYPED.match(_inner(kind)):
                    continue
                if route.framework != "FastAPI" and f"{{{a.arg}}}" not in route.path:
                    continue
                if not kind and route.framework != "FastAPI" and self._converted(route, a.arg):
                    continue
                env[a.arg] = Taint(f"parameter `{a.arg}`", self._ref(a), names=frozenset({a.arg}))
        w.block(fn.body, env)

    def _converted(self, route, name: str) -> bool:
        """<int:id> in Flask and Django. The route info no longer has the converter, so the route's own line is read."""
        text = self.py.repo.files[route.ref.path].lines(route.ref.line_start, route.ref.line_end, 2000)
        return bool(re.search(rf"<(int|float|uuid|slug):{name}>", text))

    def _ref(self, n: ast.AST) -> SourceRef:
        return SourceRef(path=self.f.path, line_start=n.lineno, line_end=n.end_lineno, excerpt=self.f.lines(n.lineno, n.end_lineno, 300))

    def _sink(self, kind: str, taint: Taint | None, n: ast.AST, sink: str) -> None:
        if self.through and taint and taint.ref.path == self.f.path and self.span[0] <= taint.ref.line_start <= self.span[1]:
            return  # its own input: found when that function is read by itself
        self.report.add(kind, taint, self.f, n.lineno, n.end_lineno or n.lineno, self.checked, sink, self.through)

    # ---------------------------------------------------------------- statements
    def block(self, body: list[ast.stmt], env: dict) -> None:
        for s in body:
            self.statement(s, env)

    def statement(self, s: ast.stmt, env: dict) -> None:
        if isinstance(s, _FN):
            if self.through is None:
                self.function(s, env)
        elif isinstance(s, ast.ClassDef):
            if self.through is None:
                self._child(f"{self.owner}{s.name}.").block(s.body, env)
        elif isinstance(s, ast.Assign):
            t = self.value(s.value, env)
            for target in s.targets:
                self.assign(target, t, env, s.value)
        elif isinstance(s, ast.AnnAssign):
            t = self.value(s.value, env) if s.value else None
            self.assign(s.target, None if _TYPED.match(ast.unparse(s.annotation)) and isinstance(s.value, ast.Call) else t, env, s.value)
        elif isinstance(s, ast.AugAssign):
            self.assign(s.target, joined([self.value(s.target, env), const(s.value) or self.value(s.value, env)]), env)
        elif isinstance(s, ast.Return):
            t = self.value(s.value, env) if s.value else None
            self.returned.append(t)
            if self.framework == "Flask" and t and "<" in t.text and self.through is None:
                self._sink("html", t, s, "the response")
        elif isinstance(s, ast.If | ast.While):
            names = self._compared(s.test, env)
            self.value(s.test, env)
            leaves = _leaves(s.body) or _leaves(s.orelse)
            before = set(self.checked)
            self.checked |= names
            branches = [dict(env), dict(env)]
            self.block(s.body, branches[0])
            self.block(s.orelse, branches[1])
            if not leaves:
                self.checked = before
            self._join(env, branches)
        elif isinstance(s, ast.For | ast.AsyncFor):
            self.assign(s.target, self.value(s.iter, env), env)
            for _ in range(2):  # a value can come from the round before
                self.block(s.body, env)
            self.block(s.orelse, env)
        elif isinstance(s, ast.With | ast.AsyncWith):
            for i in s.items:
                t = self.value(i.context_expr, env)
                if i.optional_vars is not None:
                    opened = isinstance(i.context_expr, ast.Call) and dotted(i.context_expr.func).split(".")[-1] in ("open", "connect", "cursor")
                    self.assign(i.optional_vars, None if opened else t, env)
            self.block(s.body, env)
        elif isinstance(s, ast.Try | ast.TryStar):
            branches = [dict(env)]
            self.block(s.body, branches[0])
            for h in s.handlers:
                branches.append(dict(env))
                self.block(h.body, branches[-1])
            self._join(env, branches)
            self.block([*s.orelse, *s.finalbody], env)
        elif isinstance(s, ast.Match):
            self.value(s.subject, env)
            branches = [dict(env) for _ in s.cases]
            for c, e in zip(s.cases, branches, strict=True):
                self.block(c.body, e)
            self._join(env, [env, *branches])
        else:
            for c in ast.iter_child_nodes(s):
                if isinstance(c, ast.expr):
                    self.value(c, env)

    @staticmethod
    def _join(env: dict, branches: list[dict]) -> None:
        merged = {k: merge(b.get(k) for b in branches) for k in {k for b in branches for k in b}}
        env.clear()
        env.update({k: v for k, v in merged.items() if v})

    def assign(self, target: ast.expr, t: Taint | None, env: dict, source: ast.expr | None = None) -> None:
        if isinstance(target, ast.Tuple | ast.List):
            parts = source.elts if isinstance(source, ast.Tuple | ast.List) and len(source.elts) == len(target.elts) else None
            for i, x in enumerate(target.elts):
                self.assign(x, self.value(parts[i], env) if parts else t, env)
        elif isinstance(target, ast.Starred):
            self.assign(target.value, t, env)
        elif isinstance(target, ast.Subscript):  # one bad entry makes the container unsafe
            name = dotted(target.value)
            if t and name:
                env[name] = merge([env.get(name), t.named(name)])
        elif name := dotted(target):
            env.pop(name, None)
            self.paths.discard(name)
            if t:
                env[name] = t.named(name)
                if isinstance(source, ast.Call) and dotted(source.func).split(".")[-1] in ("Path", "PurePath") or isinstance(source, ast.BinOp) \
                        and isinstance(source.op, ast.Div):
                    self.paths.add(name)

    def _compared(self, test: ast.expr, env: dict) -> set[str]:
        """Names in a comparison or a call. `if name:` alone checks nothing."""
        out: set[str] = set()
        for n in ast.walk(test):
            parts = []
            if isinstance(n, ast.Compare) and not any(isinstance(c, ast.Constant) and c.value in (None, "") for c in n.comparators):
                parts = [n.left, *n.comparators]
            elif isinstance(n, ast.Call):
                parts = [n.func, *n.args]
            for p in parts:
                for x in ast.walk(p):
                    if isinstance(x, ast.Name | ast.Attribute | ast.Call | ast.Subscript) and (t := self._quiet(x, env)):
                        out |= t.names | {t.label}
        return out

    def _quiet(self, n: ast.expr, env: dict) -> Taint | None:
        if isinstance(n, ast.Name | ast.Attribute) and (t := env.get(dotted(n))):
            return t
        return self._source(n)

    # ---------------------------------------------------------------- expressions
    def _source(self, n: ast.expr) -> Taint | None:
        name = ast.unparse(n) if isinstance(n, ast.Attribute | ast.Subscript | ast.Call) else ""
        if name and _REQUEST.match(name):
            return Taint(name[:80], self._ref(n))
        return None

    def value(self, n: ast.expr | None, env: dict) -> Taint | None:
        if n is None or isinstance(n, ast.Constant):
            return None
        if isinstance(n, ast.Name):
            return env.get(n.id)
        if isinstance(n, ast.Call):
            return self._call(n, env)
        if isinstance(n, ast.Attribute | ast.Subscript):
            if name := dotted(n) if isinstance(n, ast.Attribute) else "":
                if name in env:
                    return env[name]
            if isinstance(n, ast.Subscript):
                self.value(n.slice, env)
            base = self.value(n.value, env)
            if source := self._source(n):
                return source
            if base and isinstance(n, ast.Attribute):
                if n.attr in ("name", "stem", "suffix") and dotted(n.value) in self.paths:
                    return base.cleaned("file")
                if self._typed_field(n, base):
                    return None
            return base
        if isinstance(n, ast.JoinedStr):
            return joined([v.value if isinstance(v, ast.Constant) else self.value(v.value, env) for v in n.values]) if n.values else None
        if isinstance(n, ast.BinOp):
            if isinstance(n.op, ast.Add | ast.Mod | ast.Div):
                left, right = (const(x) or self.value(x, env) for x in (n.left, n.right))
                if isinstance(n.op, ast.Mod) and not isinstance(left, str):  # a remainder, or a template that is not a literal
                    return left
                return joined([left, right])
            return None
        if isinstance(n, ast.BoolOp):
            return merge([self.value(v, env) for v in n.values])
        if isinstance(n, ast.IfExp):
            names = self._compared(n.test, env)
            self.value(n.test, env)
            t = merge([self.value(n.body, env), self.value(n.orelse, env)])
            if t and names & (t.names | {t.label}):
                self.checked |= names
            return t
        if isinstance(n, ast.Compare):
            for x in (n.left, *n.comparators):
                self.value(x, env)
            return None
        if isinstance(n, ast.UnaryOp):
            self.value(n.operand, env)
            return None
        if isinstance(n, ast.NamedExpr):
            t = self.value(n.value, env)
            self.assign(n.target, t, env)
            return t
        if isinstance(n, ast.Dict):
            return merge([self.value(v, env) for v in n.values])
        if isinstance(n, ast.List | ast.Tuple | ast.Set):
            return merge([self.value(v, env) for v in n.elts])
        if isinstance(n, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp):
            inner = dict(env)
            for g in n.generators:
                self.assign(g.target, self.value(g.iter, inner), inner)
                self.checked |= {x for i in g.ifs for x in self._compared(i, inner)}
            return self.value(n.value if isinstance(n, ast.DictComp) else n.elt, inner)
        if isinstance(n, ast.Await | ast.Starred | ast.FormattedValue | ast.YieldFrom | ast.Yield):
            return self.value(n.value, env)
        if isinstance(n, ast.Lambda):
            self.value(n.body, {k: v for k, v in env.items() if k not in {a.arg for a in n.args.args}})
        return None

    def _typed_field(self, n: ast.Attribute, base: Taint) -> bool:
        """body.id where the body's class says `id: int`"""
        m = re.search(r"^\s*(?:async\s+)?(?:def\b.*?)?\b" + re.escape(dotted(n.value)) + r"\s*:\s*([A-Za-z_][\w.]*)", base.ref.excerpt or "", re.S)
        hit = m and self.py._definition(self.f, m[1].split(".")[-1])
        cls = hit[1] if hit else None
        if not isinstance(cls, ast.ClassDef):
            return False
        field = next((s for s in cls.body if isinstance(s, ast.AnnAssign) and dotted(s.target) == n.attr), None)
        if field is None:
            return False
        kind = ast.unparse(field.annotation)
        if _TYPED.match(kind):
            return True
        other = self.py._definition(self.py.repo.files[hit[0].path], kind.split(" ")[0]) if kind.split(" ")[0].isidentifier() else None
        return bool(other and isinstance(other[1], ast.ClassDef) and any("Enum" in dotted(b) for b in other[1].bases))

    def _call(self, n: ast.Call, env: dict) -> Taint | None:
        name = dotted(n.func)
        last = name.split(".")[-1]
        base = self.value(n.func.value, env) if isinstance(n.func, ast.Attribute) else None
        args = [self.value(a, env) for a in n.args]
        named = {k.arg: self.value(k.value, env) for k in n.keywords}
        first = args[0] if args else next((named[k] for k in ("statement", "sql", "query", "command", "args", "url", "path", "filename", "content", "file")
                                           if named.get(k)), None)
        self._sinks(n, name, last, base, first, args, named, env)
        if source := self._source(n):
            return None if dotted(kwarg(n, "type")) in _CLEAN else source
        if name in _CLEAN or last in _CLEAN and "." not in name:
            return None
        for key, kinds in _PARTLY.items():
            if name == key or last == key.split(".")[-1] and ("." not in key or name.endswith(key)):
                return first.cleaned(*kinds) if first else None
        if hit := self._target(n):
            return self._enter(*hit, n, args, named, name)
        if isinstance(n.func, ast.Attribute):
            if last == "join" and not base:
                return joined([(const(n.args[0]) if n.args else None), merge(args)])
            if last == "format" and (literal := const(n.func.value)) is not None:
                lead, *rest = re.split(r"\{[^}]*\}", literal, maxsplit=1)
                return joined([lead, merge([*args, *named.values()]), *rest])
            if last in ("isdigit", "isalnum", "startswith", "endswith", "count", "index", "find", "exists", "is_file", "is_relative_to",
                        "execute", "get_or_404", "first", "one", "save", "commit"):
                return None
            if base:  # value.strip(), data.get("x"), path.resolve()
                return merge([base, *(args if last in ("replace", "joinpath", "format") else ())])
        return merge([*args, *named.values()]) if last in _PASS else None

    def _target(self, n: ast.Call) -> tuple[SourceFile, ast.AST] | None:
        """The repository's own function behind a call, when it is certain."""
        name = dotted(n.func)
        if isinstance(n.func, ast.Name):
            hit = self.py._definition(self.f, name)
        elif name.startswith(("self.", "cls.")) and name.count(".") == 1:
            cls = self.py._definition(self.f, self.owner.split(".")[0]) if self.owner else None
            return next(((cls[0], b) for b in cls[1].body if isinstance(b, _FN) and b.name == n.func.attr), None) \
                if cls and isinstance(cls[1], ast.ClassDef) else None
        elif isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and (where := self.py.resolver.name(self.f, n.func.value.id)) \
                and where[1] is None and where[0] in self.py.trees:
            target = self.py.repo.files[where[0]]
            return next(((target, b) for b in self.py.trees[where[0]].body if isinstance(b, _FN) and b.name == n.func.attr), None)
        else:
            return None
        return hit if hit and isinstance(hit[1], _FN) else None

    def _enter(self, f: SourceFile, fn, n: ast.Call, args: list, named: dict, name: str) -> Taint | None:
        if self.through is not None:  # one call deep; further calls are taken as they are
            return None
        parameters = [a.arg for a in _parameters(fn)]
        if parameters[:1] in (["self"], ["cls"]):
            parameters = parameters[1:]
        env = {p: t.named(p) for p, t in [*zip(parameters, args, strict=False), *named.items()] if t and p in parameters}
        typed = {a.arg for a in _parameters(fn) if a.annotation and _TYPED.match(ast.unparse(a.annotation))}
        w = _Walk(self.py, self.report, f, self.handlers, owner="", through=name)
        w.checked, w.span = set(self.checked), (fn.lineno, fn.end_lineno or fn.lineno)
        w.block(fn.body, {p: t for p, t in env.items() if p not in typed})
        return merge(w.returned)

    def _sinks(self, n: ast.Call, name: str, last: str, base, first, args: list, named: dict, env: dict) -> None:
        receiver = name.rsplit(".", 1)[0] if "." in name else ""
        if first and (last in ("raw", "RawSQL", "read_sql", "read_sql_query", "executescript") and (last != "raw" or "objects" in name) or
                      last == "text" and "sqlalchemy" in " ".join(self.f.modules) or
                      last in ("execute", "executemany", "fetch", "fetchrow", "fetchval", "fetch_all", "fetch_one", "extra") and
                      (SQL.search(first.text) or last.startswith("execute") and _DATABASE.search(receiver) and first.whole and
                       isinstance(n.args[0] if n.args else None, ast.Name | ast.Subscript | ast.Attribute))):
            self._sink("sql", first, n, f"{name}()")
        shell = kwarg(n, "shell")
        command = n.args[0] if n.args else kwarg(n, "args")
        if name in ("os.system", "os.popen", "commands.getoutput", "asyncio.create_subprocess_shell") or \
                last in ("getoutput", "getstatusoutput") or \
                last in _SUBPROCESS and isinstance(shell, ast.Constant) and shell.value is True:
            self._sink("shell", first, n, f"{name}()")
        elif last in _SUBPROCESS | {"create_subprocess_exec"} and isinstance(command, ast.List) and len(command.elts) > 2 and \
                const(command.elts[1]) in ("-c", "/c", "-lc"):
            self._sink("shell", self.value(command.elts[2], env), n, f"{name}()")
        if name in ("eval", "exec", "compile"):
            self._sink("code", first, n, f"{name}()")
        elif last == "render_template_string" or name in ("Template", "jinja2.Template"):
            self._sink("code", first, n, f"{name}()")
        if name in _FILES or last in ("FileResponse", "send_file"):
            for t in args[:2] if name.startswith(("shutil.", "os.rename")) else [first]:
                self._sink("file", t, n, f"{name}()")
        elif base and last in _PATH_METHODS and isinstance(n.func.value, ast.Name | ast.Call | ast.BinOp):
            holder = n.func.value
            if isinstance(holder, ast.Name) and holder.id in self.paths or isinstance(holder, ast.Call) and "Path" in ast.unparse(holder.func) or \
                    isinstance(holder, ast.BinOp) and isinstance(holder.op, ast.Div):
                self._sink("file", base, n, f"{last}()")
        if last in ("redirect", "RedirectResponse", "HttpResponseRedirect", "HttpResponsePermanentRedirect"):
            self._sink("redirect", first, n, f"{name}()")
        if last in ("Markup", "mark_safe", "HTMLResponse", "SafeString") or last in ("HttpResponse", "make_response") and first and "<" in first.text:
            self._sink("html", first, n, f"{name}()")


def _parameters(fn) -> list[ast.arg]:
    return [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]


def _defaults(fn) -> dict[str, ast.expr]:
    plain = [*fn.args.posonlyargs, *fn.args.args]
    out = {a.arg: d for a, d in zip(plain[len(plain) - len(fn.args.defaults):], fn.args.defaults, strict=True)}
    return out | {a.arg: d for a, d in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True) if d is not None}


def _inner(kind: str) -> str:
    """Annotated[int, Path()] -> int"""
    m = re.match(r"Annotated\[([^,\[\]]+(?:\[[^\]]*\])?),", kind)
    return m[1] if m else kind


def _leaves(body: list[ast.stmt]) -> bool:
    return any(isinstance(s, ast.Return | ast.Raise | ast.Continue | ast.Break) or
               isinstance(s, ast.Expr) and isinstance(s.value, ast.Call) and dotted(s.value.func).split(".")[-1] in ("abort", "exit") for s in body)

