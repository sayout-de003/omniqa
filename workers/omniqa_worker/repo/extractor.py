"""What the extractors of Java, Go, Rust, PHP and C# share. They read syntax trees; nothing is compiled or run."""

import re

from omniqa_contracts.discovery import ModelInfo, RouteInfo, SourceRef, TestInfo

from .index import Repo, Resolver, SourceFile, _descend, node_text
from .python_code import GUARD, clean_path

VERBS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")
# Types a framework fills with the signed-in user before it calls the handler.
IDENTITY = re.compile(r"(?i)(auth(?!or)|claims|principal|current_?user|admin_?user|session_?user|logged_?in|bearer|api_?key)")
_STRINGS = {"string_literal", "interpreted_string_literal", "raw_string_literal", "verbatim_string_literal", "string",
            "encapsed_string"}
_CONTENT = {"string_fragment", "string_content", "interpreted_string_literal_content", "raw_string_literal_content",
            "string_literal_content", "raw_string_content", "escape_sequence", "comment"}


def literal(node) -> str | None:
    """The value of a constant string. A string with values inserted into it gives None."""
    if node is None or node.type not in _STRINGS:
        return None
    if node.named_children:
        if any(c.type not in _CONTENT for c in node.named_children):
            return None
        return "".join(node_text(c) for c in node.named_children if c.type != "comment")
    return re.sub(r'^[@rbc]*#*"{1,3}|"{1,3}#*$|^\'|\'$', "", node_text(node))


def named(node, *types: str) -> list:
    return [c for c in node.named_children if c.type in types] if node is not None else []


def inside(node, *types: str):
    """The nearest enclosing node of one of these types."""
    p = node.parent
    while p is not None and p.type not in types:
        p = p.parent
    return p


def unique(items) -> list:
    return list(dict.fromkeys(x for x in items if x))


class Extractor:
    languages: tuple[str, ...] = ()

    def __init__(self, repo: Repo, resolver: Resolver):
        self.repo, self.resolver = repo, resolver
        self.files = [f for f in repo.of(*self.languages) if f.tree is not None]
        self.routes: list[RouteInfo] = []
        self.models: list[ModelInfo] = []
        self.tests: list[TestInfo] = []
        self._symbols = {(f.path, s.ref.line_start, s.name): s.id for f in self.files for s in f.symbols}

    def run(self) -> None:
        raise NotImplementedError

    def uses(self, f: SourceFile, *prefixes: str) -> bool:
        return any(m.startswith(prefixes) for m in f.modules)

    def ref(self, f: SourceFile, node, symbol: str | None = None) -> SourceRef:
        return f.ref(node, symbol, f.lines(node.start_point[0] + 1, node.end_point[0] + 1, 4000))

    def symbol_id(self, f: SourceFile, node, name: str) -> str | None:
        return self._symbols.get((f.path, node.start_point[0] + 1, name))

    def by_name(self, name: str, *, kinds: tuple[str, ...] = (), near: SourceFile | None = None) -> str | None:
        """The id of the only symbol with this name, looking in the same file first. Several candidates give None."""
        for files in ([near] if near else [], self.files):
            hits = [s.id for f in files for s in f.symbols if s.name == name and (not kinds or s.kind in kinds)]
            if hits:
                return hits[0] if len(hits) == 1 else None
        return None

    def limit(self, f: SourceFile, node, text: str) -> None:
        self.repo.note(f"{f.path}:{node.start_point[0] + 1}: {text}")

    def add_route(self, f: SourceFile, node, method: str | None, path: str, *, framework: str, handler: str | None = None,
                  auth=(), symbol: str | None = None) -> None:
        self.routes.append(RouteInfo(kind="backend", method=method, path=clean_path(path), handler=handler,
                                     ref=self.ref(f, node, symbol), auth=unique(auth), framework=framework))


def guard(name: str | None) -> bool:
    return bool(name and GUARD.search(name))


def descend(node, *types: str) -> list:
    """Matching descendants in source order."""
    return sorted(_descend(node, set(types)), key=lambda n: (n.start_byte, -n.end_byte)) if node is not None else []
