"""Follows request input to dangerous calls: within a function, and through one call into another function.

This reads code. It does not prove that the path can be reached, so every result is a possible problem."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace

from omniqa_contracts.discovery import SourceRef, StaticIssue
from omniqa_contracts.enums import Confidence, Severity

from .index import Repo, SourceFile

KINDS = ("sql", "shell", "code", "file", "redirect", "html")
ALL = frozenset(KINDS)
SQL = re.compile(r"(?i)\b(select\s[^;]*\sfrom|insert\s+into|update\s+[\w\"`.]+\s+set|delete\s+from|where\s|order\s+by)")
ANCHORED = re.compile(r"^(/[^/\\]|\?|#|https?://[^/{}]+/)")  # the target host can no longer be chosen
_RULES = {
    "sql": ("Request input may reach an SQL statement", Severity.HIGH, "Use bound parameters."),
    "shell": ("Request input may reach a shell command", Severity.CRITICAL, "Pass a fixed command and a list of arguments, without a shell."),
    "code": ("Request input may be run as code", Severity.CRITICAL, "Do not evaluate input."),
    "file": ("Request input may choose a file path", Severity.HIGH, "Check that the resolved path stays inside the allowed folder."),
    "redirect": ("Request input may choose a redirect target", Severity.MEDIUM, "Allow only known targets or paths of your own site."),
    "html": ("Request input may reach a page without escaping", Severity.HIGH, "Escape the value or use a template that does."),
}
# Pattern rules that say less about the same line.
REPLACES = {"sql": {"sql-string-building"}, "shell": {"shell-command"}, "code": {"dynamic-eval"}, "file": set(), "redirect": set(),
            "html": {"unescaped-html", "inner-html"}}


@dataclass(frozen=True, eq=False)
class Taint:
    """A value that a visitor controls."""

    label: str  # req.query.id
    ref: SourceRef
    clean: frozenset = frozenset()  # sinks it can no longer harm
    text: str = ""  # literal text that was joined with it
    names: frozenset = frozenset()  # what the value was called on its way
    whole: bool = True  # nothing was joined in front of it

    def named(self, name: str) -> "Taint":
        return replace(self, names=self.names | {name})

    def cleaned(self, *kinds: str) -> "Taint | None":
        left = self.clean | set(kinds)
        return None if left >= ALL else replace(self, clean=left)


def merge(taints: Iterable[Taint | None]) -> Taint | None:
    """Joined or alternative values: safe only where every one of them is."""
    found = [t for t in taints if t]
    if not found:
        return None
    first = min(found, key=lambda t: len(t.clean))
    return replace(first, clean=frozenset.intersection(*(t.clean for t in found)), text=" ".join(t.text for t in found)[:500],
                   names=frozenset().union(*(t.names for t in found)), whole=all(t.whole for t in found))


def joined(parts: list[str | Taint | None]) -> Taint | None:
    """A string made of literal text, tainted values and other values (None)."""
    t = merge(p for p in parts if isinstance(p, Taint))
    if t is None:
        return None
    lead = parts[0] if isinstance(parts[0], str) else ""
    text = " x ".join(p if isinstance(p, str) else p.text if p else "" for p in parts)[:500]
    t = replace(t, text=text, whole=t.whole and not lead)
    return t.cleaned("redirect") if ANCHORED.match(lead) else t


class Report:
    def __init__(self, repo: Repo):
        self.repo = repo
        self.found: dict[tuple, StaticIssue] = {}

    def add(self, kind: str, taint: Taint | None, f: SourceFile, start: int, end: int, checked: set[str], sink: str,
            through: str | None = None) -> None:
        if taint is None or kind in taint.clean:
            return
        seen_check = bool(checked & (taint.names | {taint.label}))
        confidence = Confidence.LOW if seen_check else Confidence.MEDIUM
        key = (kind, f.path, start)
        old = self.found.get(key)
        if old and (old.confidence == Confidence.MEDIUM or confidence == Confidence.LOW):
            return
        title, severity, advice = _RULES[kind]
        detail = f"{taint.label} ({taint.ref.path}:{taint.ref.line_start}) goes to {sink} ({f.path}:{start})"
        detail += f" through {through}(). " if through else ". "
        if seen_check:
            detail += "The value is compared with something first, which may be enough. "
        detail += f"This was found by reading the code and is not confirmed at run time. {advice}"
        self.found[key] = StaticIssue(
            rule=f"flow-{kind}", title=title, severity=severity, confidence=confidence, category="injection", detail=detail,
            ref=SourceRef(path=f.path, line_start=start, line_end=end, excerpt=f.lines(start, end, 1000)), source=taint.ref)


def combine(pattern: list[StaticIssue], flows: list[StaticIssue]) -> list[StaticIssue]:
    """Drops a pattern result where a flow result explains the same line."""
    covered = {(rule, i.ref.path, line) for i in flows for rule in REPLACES[i.rule.removeprefix("flow-")]
               for line in range(i.ref.line_start, (i.ref.line_end or i.ref.line_start) + 1)}
    return [i for i in pattern if (i.rule, i.ref.path, i.ref.line_start) not in covered] + flows
