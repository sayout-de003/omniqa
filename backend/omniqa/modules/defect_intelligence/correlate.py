"""Links a failure to source locations. Each location says why it was chosen and how strong that reason is."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.discovery import AnalysisBundle, RouteInfo, SourceRef, SymbolInfo
from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import EvidenceLevel as E

from ..knowledge_graph.paths import area, match, normalize, segments

_PY = re.compile(r'File "([^"]+)", line (\d+)(?:, in ([\w<>.]+))?')
_JS = re.compile(r"(?:at (?:async )?([\w$.<>\[\] ]+?) \(|at |@)((?:https?://|/|\w:\\|[\w.-]+/)[^\s():]*(?::\d+/[^\s():]*)?):(\d+):\d+\)?")
_JAVA = re.compile(r"at ([\w.$]+)\(([\w$]+\.(?:java|kt)):(\d+)\)")
_OTHER = re.compile(r"((?:[\w.-]+/)*[\w.-]+\.(?:php|rb|go|cs|rs))(?::|:line |\()(\d+)")
_EXCEPTION = re.compile(r"\b((?:[A-Z]\w*)?(?:Error|Exception|Fault)): ?([^\n<]{0,300})")


@dataclass
class Location:
    ref: SourceRef
    reason: str
    confidence: str
    evidence_level: str

    def dump(self) -> dict[str, Any]:
        return {**self.ref.model_dump(), "reason": self.reason, "confidence": self.confidence, "evidence_level": self.evidence_level}


def reported(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Source locations that a repository scan or a database check gave with its observation, with the rule's id."""
    rule = str(data.get("rule") or "")[:80]
    out = []
    for item in (data.get("source") or [])[:10]:
        ref = SourceRef.model_validate(item)
        path = ref.path.replace("\\", "/")
        if path.startswith("/") or ".." in path.split("/"):
            continue
        out.append(Location(ref, "Reported by a check", C.MEDIUM, E.CORRELATED).dump() | ({"rule": rule} if rule else {}))
    return out


@dataclass
class Correlation:
    locations: list[Location] = field(default_factory=list)
    text: str = ""
    evidence_level: str = E.RUNTIME
    confidence: str = C.LOW
    basis: list[str] = field(default_factory=list)

    def root_cause(self) -> dict[str, Any]:
        if not self.text:
            return {}
        return {"text": self.text, "evidence_level": self.evidence_level, "confidence": self.confidence, "basis": self.basis}


def frames(text: str) -> list[tuple[str, int, str | None]]:
    """(path, line, function), innermost first."""
    python = [(m[1], int(m[2]), m[3]) for m in _PY.finditer(text)]
    if python:
        return python[::-1]
    js = [(urlsplit(m[2]).path if "://" in m[2] else m[2], int(m[3]), m[1]) for m in _JS.finditer(text)]
    java = [("/".join(m[1].split(".")[:-2] + [m[2]]), int(m[3]), m[1].split(".")[-1]) for m in _JAVA.finditer(text)]
    return js or java or [(m[1], int(m[2]), None) for m in _OTHER.finditer(text)]


class SourceIndex:
    def __init__(self, bundle: AnalysisBundle):
        self.bundle = bundle
        self.files = [f["path"] for f in bundle.files if f.get("path")]
        self.symbols = {s.id: s for s in bundle.symbols}

    def file(self, path: str) -> str | None:
        """The repository file for a path from a deployed machine: the longest unambiguous common ending."""
        want = [p for p in path.replace("\\", "/").split("/") if p not in ("", ".")]
        best, size, tie = None, 0, False
        for f in self.files:
            have = f.split("/")
            n = 0
            while n < min(len(have), len(want)) and have[-1 - n] == want[-1 - n]:
                n += 1
            if n and n == size:
                tie = True
            elif n > size:
                best, size, tie = f, n, False
        return None if tie else best

    def symbol_at(self, path: str, line: int) -> SymbolInfo | None:
        inside = [s for s in self.bundle.symbols if s.ref.path == path and s.ref.line_start <= line <= (s.ref.line_end or s.ref.line_start)]
        return max(inside, key=lambda s: s.ref.line_start, default=None)

    def route(self, method: str, path: str) -> tuple[RouteInfo, bool] | None:
        routes = {r.path: r for r in self.bundle.routes if r.kind == "backend" and (r.method or method).upper() == method.upper()}
        hit = match(path, routes)
        return (routes[hit[0]], hit[1]) if hit else None


def _signs_in(path: str) -> bool:
    return area(path)[0] == "auth.login"


def _route_ref(index: SourceIndex, r: RouteInfo) -> SourceRef:
    s = index.symbols.get(r.handler or "")
    return s.ref.model_copy(update={"symbol": s.name}) if s else r.ref


def correlate(index: SourceIndex | None, *, failed_requests: Iterable[dict[str, Any]] = (), console_errors: Iterable[str] = (),
              requests: Iterable[dict[str, Any]] = (), access_failure: bool = False, page_route: str | None = None) -> Correlation:
    out = Correlation()
    failed, console = list(failed_requests), list(console_errors)
    seen: set[tuple[str, int]] = set()

    def add(ref: SourceRef, reason: str, confidence: str, level: str) -> None:
        if (ref.path, ref.line_start) not in seen and len(out.locations) < 10:
            seen.add((ref.path, ref.line_start))
            out.locations.append(Location(ref, reason, confidence, level))

    # 1. A stack trace names the line itself.
    for source, text in [*((f"response of {r.get('method')} {r.get('route')}", str(r.get("body") or r.get("body_excerpt") or "")) for r in failed),
                         *(("browser console", t) for t in console)]:
        error = _EXCEPTION.search(text)
        if error and not out.text:
            out.text = f"{error[1]}: {error[2].strip()}".strip().rstrip(":")
            out.confidence, out.basis = C.MEDIUM, [f"Error text in the {source}"]
        if index is None:
            continue
        hits = 0
        for path, line, fn in frames(text):
            repo_path = index.file(path)
            if repo_path is None:  # library code, or a bundled file without a source map
                continue
            symbol = index.symbol_at(repo_path, line)
            add(SourceRef(path=repo_path, line_start=line, symbol=symbol.name if symbol else fn, excerpt=symbol.ref.excerpt if symbol else None),
                f"Stack trace in the {source}", C.HIGH if hits == 0 else C.MEDIUM, E.RUNTIME)
            if hits == 0 and out.text:
                out.text += f" at {repo_path}:{line}"
                out.confidence = C.HIGH
                out.basis.append(f"The stack trace points to {repo_path}:{line}")
            hits += 1
    if index is None:
        return out

    # 2. The route that served a failed request.
    for r in failed:
        hit = index.route(str(r.get("method") or "GET"), str(r.get("route") or urlsplit(str(r.get("url", ""))).path))
        if not hit:
            continue
        route, exact = hit
        ref = _route_ref(index, route)
        add(ref, f"Handles {route.method} {route.path}, which returned {r.get('status')}", C.HIGH if exact else C.LOW, E.CORRELATED)
        if not out.text:
            out.text = f"{ref.symbol or 'The handler'} in {ref.path} serves {route.method} {route.path}, which returned {r.get('status')}. The exact line is not known."
            out.evidence_level, out.confidence = E.CORRELATED, C.MEDIUM if exact else C.LOW
            out.basis = [f"{r.get('method')} {r.get('route')} returned {r.get('status')}", f"The source maps {route.path} to {ref.path}"]
        for call in (index.symbols[route.handler].calls if route.handler in index.symbols else []):
            callee = index.symbols.get(call)
            if callee:
                add(callee.ref.model_copy(update={"symbol": callee.name}), f"Called by {ref.symbol}", C.LOW, E.CORRELATED)

    # 3. No request failed: the page that showed the failure, then the routes that the scenario used, writes first.
    used = [(str(r.get("method") or "GET"), str(r.get("route") or "")) for r in requests]
    if not page_route or not _signs_in(page_route):  # signing in was only the way there
        used = [x for x in used if not _signs_in(x[1])]
    # The way to the failing page is not a suspect either. What it loaded itself still is, and so is everything that was changed.
    shown = [i for i, (method, path) in enumerate(used) if page_route and method == "GET" and normalize(path) == normalize(page_route)]
    if shown:
        used = [x for i, x in enumerate(used) if i >= shown[-1] or x[0] not in ("GET", "HEAD")]
    ranked = ([("GET", page_route)] if page_route else []) + sorted(used, key=lambda x: x[0] == "GET")
    for method, path in list(dict.fromkeys(ranked))[:20]:
        hit = index.route(method, path) if path else None
        if not hit or not segments(path):
            continue
        route, exact = hit
        ref = _route_ref(index, route)
        unguarded = access_failure and not route.auth
        if unguarded and not out.text:
            peers = [x for x in index.bundle.routes if x.auth and x.kind == "backend" and x is not route and segments(x.path)[:1] == segments(route.path)[:1]]
            out.text = f"{route.method} {route.path} has no access check in the source ({ref.path}:{ref.line_start})."
            out.evidence_level, out.confidence = E.CORRELATED, C.HIGH if peers and exact else C.MEDIUM
            out.basis = ["The page was shown to someone who should not see it", "No guard was found on the route"]
            if peers:
                out.basis.append(f"A similar route, {peers[0].path}, is guarded by {', '.join(peers[0].auth)}")
        add(ref, "Route without an access check" if unguarded else f"Used by the failed scenario ({route.method} {route.path})",
            (C.HIGH if exact else C.MEDIUM) if unguarded else C.LOW, E.CORRELATED)
    return out
