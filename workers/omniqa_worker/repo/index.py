"""File inventory and the language-neutral index of symbols, imports and calls."""

import hashlib
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from omniqa_contracts.discovery import SourceRef, SymbolInfo

from .languages import EXTENSIONS, GRAMMARS, JS, OTHER, parse
from .secrets import redact
from .source import MAX_FILES, SKIP_DIRS

MAX_FILE_BYTES = 1024 * 1024
MAX_EXCERPT = 4000
EXCERPT_BUDGET = 10 * 1024 * 1024


@dataclass
class SourceFile:
    path: str
    language: str
    data: bytes
    text: str
    tree: object = None
    symbols: list[SymbolInfo] = field(default_factory=list)
    # local name -> (module specifier, original name; None = the module itself)
    aliases: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    modules: list[str] = field(default_factory=list)  # every import specifier

    def ref(self, node, symbol: str | None = None, excerpt: str | None = None) -> SourceRef:
        return SourceRef(path=self.path, line_start=node.start_point[0] + 1, line_end=node.end_point[0] + 1,
                         symbol=symbol, excerpt=excerpt)

    def lines(self, start: int, end: int | None = None, limit: int = 300) -> str:
        return redact("\n".join(self.text.split("\n")[start - 1:end or start]))[:limit]


@dataclass
class Repo:
    root: Path
    files: dict[str, SourceFile] = field(default_factory=dict)
    inventory: list[dict] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    _notes: dict[str, int] = field(default_factory=dict)

    def note(self, text: str) -> None:
        """Disclose a limit. Repeats are counted instead of listed."""
        self._notes[text] = self._notes.get(text, 0) + 1

    def notes(self) -> list[str]:
        return [t if n == 1 else f"{t} ({n} times)" for t, n in self._notes.items()][:300]

    def of(self, *languages: str) -> list[SourceFile]:
        return [f for f in self.files.values() if f.language in languages]


def node_text(node) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def string_value(node) -> str | None:
    """A literal string. Template substitutions become {name}; anything computed gives None."""
    if node is None:
        return None
    if node.type in ("string", "string_literal", "interpreted_string_literal", "raw_string_literal", "encapsed_string"):
        t = node_text(node)
        return t[1:-1] if len(t) >= 2 else ""
    if node.type == "template_string":
        out = node_text(node)[1:-1]
        return re.sub(r"\$\{([^}]*)\}", lambda m: "{" + (re.findall(r"\w+", m[1]) or ["value"])[-1] + "}", out)
    return None


def load(root: Path, check: Callable[[], None]) -> Repo:
    repo = Repo(root)
    for base, dirs, names in os.walk(root, followlinks=False):
        check()
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not os.path.islink(os.path.join(base, d)))
        for name in sorted(names):
            p = Path(base, name)
            rel = p.relative_to(root).as_posix()
            if p.is_symlink() or not p.is_file():
                continue
            suffix = p.suffix.lower()
            language = EXTENSIONS.get(suffix) or OTHER.get(suffix)
            if language is None and not (name.startswith(".env") or name in ("Dockerfile", "Pipfile", "Makefile")):
                continue
            if len(repo.inventory) >= MAX_FILES:
                repo.note(f"Only the first {MAX_FILES} files were indexed.")
                return repo
            if p.stat().st_size > MAX_FILE_BYTES:
                repo.note(f"{rel} was skipped: larger than {MAX_FILE_BYTES >> 10} KB.")
                continue
            data = p.read_bytes()
            if b"\0" in data[:4096]:
                continue
            text = data.decode("utf-8", "replace")
            lines = text.count("\n") + 1
            repo.inventory.append({"path": rel, "language": language or "text", "lines": lines,
                                   "sha256": hashlib.sha256(data).hexdigest()})
            if suffix in EXTENSIONS and len(text) / lines > 400:
                repo.note(f"{rel} was not parsed: it looks minified or generated.")
                continue
            repo.files[rel] = SourceFile(rel, language or "text", data, text)
    return repo


_CALLEE = re.compile(r"[A-Za-z_$][\w$]*(?:(?:\?\.|\.|::|->)[A-Za-z_$][\w$]*)*$")


def callee_name(node) -> str | None:
    text = re.sub(r"\s+", "", node_text(node))[-200:]
    m = _CALLEE.search(text)
    return re.sub(r"\?\.|::|->", ".", m[0]) if m else None


def _function_value(node):
    """The function assigned to a variable, looking through wrappers such as memo(() => ...)."""
    v = node.child_by_field_name("value")
    if v is not None and v.type == "call_expression":
        args = v.child_by_field_name("arguments")
        inner = [c for c in args.named_children if c.type in ("arrow_function", "function_expression")] if args else []
        callee = callee_name(v.child_by_field_name("function")) or ""
        if inner and callee.split(".")[-1] in ("memo", "forwardRef", "asyncHandler", "useCallback"):
            return inner[0]
    return v if v is not None and v.type in ("arrow_function", "function_expression", "function") else None


def index(repo: Repo, check: Callable[[], None]) -> None:
    budget = EXCERPT_BUDGET
    for f in repo.files.values():
        grammar = GRAMMARS.get(f.language)
        if grammar is None:
            continue
        check()
        f.tree = parse(f.language, f.data)
        root = f.tree.root_node
        if root.has_error:
            repo.note(f"{f.path} has syntax the parser could not read; results for it may be incomplete.")
        seen: dict[str, int] = {}
        stack = [(root, "", None)]
        while stack:
            node, prefix, current = stack.pop()
            kind, name = grammar.defs.get(node.type), None
            if kind:
                name = node_text(node.child_by_field_name("name"))
                if f.language == "go" and node.type == "method_declaration":
                    recv = re.findall(r"\w+", node_text(node.child_by_field_name("receiver")))
                    name = f"{recv[-1]}.{name}" if recv else name
                if f.language == "python" and kind == "function" and current and current.kind == "class":
                    kind = "method"
            elif node.type == "variable_declarator" and f.language in JS and _function_value(node) is not None:
                kind, name = "function", node_text(node.child_by_field_name("name"))
            elif node.type in grammar.scopes:
                scope = re.findall(r"\w+", node_text(node.child_by_field_name(grammar.scopes[node.type])))
                prefix = f"{prefix}{scope[0]}." if scope else prefix
            if kind and name:
                qualified = prefix + name
                seen[qualified] = n = seen.get(qualified, 0) + 1
                sid = f"{f.path}::{qualified}" + (f"#{n}" if n > 1 else "")
                excerpt = None
                if budget > 0:
                    excerpt = redact(node_text(node)[:MAX_EXCERPT])
                    budget -= len(excerpt)
                    if budget <= 0:
                        repo.note("Source excerpts stop here: the size limit was reached.")
                current = SymbolInfo(id=sid, name=name, kind=kind, ref=f.ref(node, qualified, excerpt))
                f.symbols.append(current)
                prefix = qualified + "."
            elif node.type in grammar.calls and current is not None:
                callee = callee_name(node.child_by_field_name(grammar.calls[node.type]))
                if callee and callee not in current.calls and len(current.calls) < 200:
                    current.calls.append(callee)
            _imports(f, node, repo)
            for child in reversed(node.named_children):
                stack.append((child, prefix, current))


def _imports(f: SourceFile, node, repo: Repo) -> None:
    t = node.type
    if f.language in JS:
        if t in ("import_statement", "export_statement"):
            spec = string_value(node.child_by_field_name("source"))
            if spec is None:
                return
            f.modules.append(spec)
            for c in _descend(node, {"import_specifier", "namespace_import", "import_clause"}):
                if c.type == "import_specifier":
                    original = node_text(c.child_by_field_name("name"))
                    f.aliases[node_text(c.child_by_field_name("alias")) or original] = (spec, original)
                elif c.type == "namespace_import":
                    f.aliases[node_text(c.named_children[-1])] = (spec, None)
                else:
                    for d in c.named_children:
                        if d.type == "identifier":
                            f.aliases[node_text(d)] = (spec, "default")
        elif t == "call_expression":
            fn = node_text(node.child_by_field_name("function"))
            if fn not in ("require", "import"):
                return
            args = node.child_by_field_name("arguments")
            arg = args.named_children[0] if args and args.named_children else None
            if arg is None or arg.type != "string":
                repo.note(f"{f.path}: a dynamic {fn}() could not be resolved.")
                return
            spec = string_value(arg)
            f.modules.append(spec)
            parent = node.parent
            if fn == "require" and parent is not None and parent.type == "variable_declarator":
                target = parent.child_by_field_name("name")
                if target.type == "identifier":
                    f.aliases[node_text(target)] = (spec, "default")
                else:
                    for c in target.named_children:
                        names = re.findall(r"[\w$]+", node_text(c))
                        if names:
                            f.aliases[names[-1]] = (spec, names[0])
    elif f.language == "python":
        if t == "import_statement":
            for c in node.named_children:
                if c.type == "aliased_import":
                    mod = node_text(c.child_by_field_name("name"))
                    f.aliases[node_text(c.child_by_field_name("alias"))] = (mod, None)
                else:
                    mod = node_text(c)
                    f.aliases[mod.split(".")[0]] = (mod.split(".")[0], None)
                f.modules.append(mod)
        elif t == "import_from_statement":
            mod_node = node.child_by_field_name("module_name")
            mod = node_text(mod_node)
            f.modules.append(mod)
            for c in node.children_by_field_name("name"):
                if c.type == "aliased_import":
                    original = node_text(c.child_by_field_name("name"))
                    f.aliases[node_text(c.child_by_field_name("alias"))] = (mod, original)
                else:
                    f.aliases[node_text(c)] = (mod, node_text(c))
            if any(c.type == "wildcard_import" for c in node.children):
                repo.note(f"{f.path}: names from `from {mod} import *` are not tracked.")
        elif t == "call" and node_text(node.child_by_field_name("function")).split(".")[-1] in (
                "import_module", "__import__"):
            repo.note(f"{f.path}: a dynamic import could not be resolved.")
    elif (f.language, t) in {("java", "import_declaration"), ("csharp", "using_directive"),
                             ("rust", "use_declaration"), ("go", "import_spec"), ("php", "namespace_use_clause")}:
        text = node_text(node.child_by_field_name("path")) if f.language == "go" else node_text(node)
        text = re.sub(r"^(import|using|use)\s+(static\s+)?|\s+as\s+\w+|[;\"`]", "", text).strip()
        if text:
            f.modules.append(text)


def _descend(node, types: set[str]) -> list:
    out, stack = [], [node]
    while stack:
        n = stack.pop()
        if n.type in types:
            out.append(n)
        stack.extend(n.named_children)
    return out


class Resolver:
    """Maps import specifiers to repository files. Returns None for packages and for anything ambiguous."""

    JS_SUFFIXES = ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js", "/index.jsx")

    def __init__(self, repo: Repo):
        self.repo = repo
        self.paths = set(repo.files)
        self.by_name: dict[str, list[str]] = {}
        for p in self.paths:
            self.by_name.setdefault(p.rsplit("/", 1)[-1], []).append(p)
        self.js_aliases = self._tsconfig()
        go = repo.files.get("go.mod")
        m = re.search(r"^module\s+(\S+)", go.text, re.M) if go else None
        self.go_module = m[1] if m else None

    def _tsconfig(self) -> list[tuple[str, str]]:
        out = []
        for path, f in self.repo.files.items():
            if path.rsplit("/", 1)[-1] not in ("tsconfig.json", "jsconfig.json", "tsconfig.app.json"):
                continue
            base = path.rsplit("/", 1)[0] + "/" if "/" in path else ""
            m = re.search(r'"baseUrl"\s*:\s*"([^"]*)"', f.text)
            root = os.path.normpath(base + (m[1] if m else ".")) + "/"
            for key, target in re.findall(r'"([^"]+)/\*"\s*:\s*\[\s*"([^"]+)/\*"', f.text):
                out.append((key + "/", os.path.normpath(root + target) + "/"))
        return out or [("@/", "src/"), ("@/", "")]

    def _suffix(self, tail: str) -> str | None:
        hits = [p for p in self.by_name.get(tail.rsplit("/", 1)[-1], ()) if p == tail or p.endswith("/" + tail)]
        return hits[0] if len(hits) == 1 else (tail if tail in hits else None)

    def file(self, f: SourceFile, spec: str) -> str | None:
        here = f.path.rsplit("/", 1)[0] if "/" in f.path else ""
        if f.language in JS:
            if spec.startswith("."):
                bases = [os.path.normpath(os.path.join(here, spec))]
            else:
                bases = [os.path.normpath(to + spec[len(key):]) for key, to in self.js_aliases if spec.startswith(key)]
            for b in bases:
                # `./x.js` in TypeScript sources usually means x.ts
                for candidate in (b, re.sub(r"\.[cm]?js$", "", b)):
                    for s in self.JS_SUFFIXES:
                        if candidate + s in self.paths:
                            return candidate + s
            return None
        if f.language == "python":
            dots = len(spec) - len(spec.lstrip("."))
            tail = spec[dots:].replace(".", "/")
            if dots:
                parts = here.split("/") if here else []
                parts = parts[: len(parts) - (dots - 1)] if dots > 1 else parts
                base = "/".join([*parts, tail] if tail else parts)
                options = [base + ".py", (base + "/" if base else "") + "__init__.py"]
                return next((o for o in options if o in self.paths), None)
            return self._suffix(tail + ".py") or self._suffix(tail + "/__init__.py") if tail else None
        if f.language == "java":
            return self._suffix(spec.replace(".", "/") + ".java")
        if f.language == "php":
            tail = spec.lstrip("\\").replace("\\", "/")
            return self._suffix(tail + ".php") or self._suffix(tail.split("/", 1)[-1] + ".php")
        if f.language == "rust" and spec.startswith("crate::"):
            parts = re.split(r"::", re.sub(r"::?\{.*|::\*", "", spec))[1:]
            for n in range(len(parts), 0, -1):
                base = "src/" + "/".join(parts[:n])
                hit = self._suffix(base + ".rs") or self._suffix(base + "/mod.rs")
                if hit:
                    return hit
        if f.language == "go" and self.go_module and spec.startswith(self.go_module + "/"):
            folder = spec[len(self.go_module) + 1:]
            return next((p for p in sorted(self.paths) if p.rsplit("/", 1)[0] == folder and p.endswith(".go")), None)
        return None

    def name(self, f: SourceFile, local: str) -> tuple[str, str | None] | None:
        """(file, original name) behind an imported local name. `from pkg import module` gives (module file, None)."""
        if local not in f.aliases:
            return None
        spec, original = f.aliases[local]
        if f.language == "python" and original:
            sub = self.file(f, spec + original if spec.endswith(".") else f"{spec}.{original}")
            if sub:
                return sub, None
        path = self.file(f, spec)
        if path is None:
            return None
        if f.language == "python" and original:  # follow one re-export through a package __init__
            target = self.repo.files[path]
            if original in target.aliases and not any(s.name == original for s in target.symbols):
                spec2, original2 = target.aliases[original]
                deeper = self.file(target, spec2)
                if deeper and deeper != path:
                    return deeper, original2
        return path, original


def resolve(repo: Repo, resolver: Resolver) -> list[tuple[str, str]]:
    """Replaces callee names with symbol ids where the target is certain. Returns the file import graph."""
    edges = set()
    tables = {p: {s.id.split("::", 1)[1]: s.id for s in f.symbols} for p, f in repo.files.items()}
    for f in repo.files.values():
        for spec in f.modules:
            target = resolver.file(f, spec)
            if target and target != f.path:
                edges.add((f.path, target))
        for local in f.aliases if f.language == "python" else ():
            hit = resolver.name(f, local)
            if hit and hit[0] != f.path:
                edges.add((f.path, hit[0]))
        local_names = tables[f.path]
        for s in f.symbols:
            owner = s.id.split("::", 1)[1].rsplit(".", 1)[0]
            s.calls = [_resolve_call(c, f, owner, local_names, tables, resolver) for c in s.calls]
    if any(f.language == "csharp" for f in repo.files.values()):
        repo.note("C# using directives name namespaces, so they are not linked to files.")
    return sorted(edges)


def _resolve_call(call: str, f: SourceFile, owner: str, local: dict[str, str], tables, resolver: Resolver) -> str:
    head, _, rest = call.partition(".")
    if head in ("self", "this", "cls") and rest:
        return local.get(f"{owner}.{rest}", call)
    if call in local and head not in f.aliases:
        return local[call]
    hit = resolver.name(f, head)
    if hit:
        path, original = hit
        wanted = ".".join(x for x in (original if original != "default" else head, rest) if x)
        if wanted in tables[path]:
            return tables[path][wanted]
        if original in (None, "default") and rest in tables[path]:
            return tables[path][rest]
    return call
