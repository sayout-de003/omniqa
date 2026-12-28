"""From an objective in plain words to features. Pure functions, and every match can be explained."""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..knowledge_graph.paths import singular
from .presets import COMMON, GENERIC, PERSONA_WORDS, RELATED


def stem(word: str) -> str:
    w = singular(word.lower())
    for end, least in (("ing", 6), ("ed", 5)):
        if w.endswith(end) and len(w) >= least:
            w = w[: -len(end)]
            break
    return w[:-1] if w.endswith("e") and len(w) > 3 else w


def words(text: str) -> dict[str, str]:
    """stem -> the word as it was written"""
    out: dict[str, str] = {}
    for w in re.findall(r"[^\W_]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)):
        if len(w) > 1 and not w.isdigit():
            out.setdefault(stem(w), w.lower())
    return out


_COMMON = {stem(w) for w in COMMON}
_GENERIC = {stem(w) for w in GENERIC}
_RELATED = [{stem(w) for w in group} for group in RELATED]


@dataclass(frozen=True)
class Known:
    """What is known about one feature."""

    id: str
    key: str
    name: str
    parent_id: str | None = None
    texts: tuple[str, ...] = ()  # headings of its pages and statements of its rules


@dataclass
class Scope:
    """`weights` is empty when the objective names no known feature: then everything counts, in the order of risk."""

    weights: dict[str, float] = field(default_factory=dict)
    matches: list[dict[str, Any]] = field(default_factory=list)
    explanation: str = ""

    def dump(self) -> dict[str, Any]:
        return {"features": self.matches, "explanation": self.explanation, "fallback": not self.weights}


def _with_relatives(found: Iterable[str], known: dict[str, Known]) -> dict[str, float]:
    """An area brings everything it offers. A single capability brings its area with half the weight."""
    chosen = set(found)
    out = dict.fromkeys(chosen, 1.0)
    for f in known.values():
        if f.parent_id in chosen:
            out[f.id] = 1.0
    for id_ in chosen:
        parent = known[id_].parent_id
        if parent in known:
            out.setdefault(parent, 0.5)
    return out


def match(objective: str, features: list[Known], *, chosen: list[str] = (), search: list[str] | None = None) -> Scope:
    """`search`: words of a ready-made objective, used in place of the text. An empty list means the whole application."""
    known = {f.id: f for f in features}
    if chosen:
        ids = [i for i in chosen if i in known]
        return Scope(_with_relatives(ids, known), [
            {"id": i, "name": known[i].name, "reason": "Chosen by hand."} for i in ids], "The features were chosen by hand.")
    if search == []:
        return Scope(explanation="This objective is about the whole application, so the work goes in the order of risk.")
    asked = words(" ".join(search) if search else objective)
    asked = {s: w for s, w in asked.items() if s not in _COMMON}
    if not asked:
        return Scope(explanation="The objective names no part of the application, so the work goes in the order of risk.")

    own = {f.id: words(f"{f.name} {f.key.replace('area.', ' ').replace('.', ' ')}") for f in features}
    told = {f.id: words(" ".join(f.texts)) for f in features}
    nouns = {s: w for s, w in asked.items() if s not in _GENERIC}
    found: dict[str, str] = {}
    for f in features:
        if hit := [w for s, w in nouns.items() if s in own[f.id]]:
            found[f.id] = f"Its name contains {_quoted(hit)}."
    if not found:
        for f in features:
            hit = [w for s, w in nouns.items() if s in told[f.id]]
            if hit and sum(any(stem(w) in told[x.id] for w in hit) for x in features) <= max(1, len(features) // 2):
                found[f.id] = f"Its pages or rules mention {_quoted(hit)}."
    if not found:
        for s, w in nouns.items():
            near = {x for group in _RELATED if s in group for x in group}
            for f in features:
                if hit := [own[f.id][x] for x in sorted(near) if x in own[f.id]]:
                    found.setdefault(f.id, f"{_quoted(hit)} is related to {_quoted([w])}.")
    if not found:
        return Scope(explanation=f"No known feature matches {_quoted(list(asked.values()))}, so the work goes in the order of risk. "
                                 "Choose features by hand to aim it.")
    # "create an order" means creating, when that is known as a capability of its own.
    verbs = {s for s in asked if s in _GENERIC}
    narrow = {i for i in found if verbs & own[i].keys()}
    if narrow:
        found = {i: r for i, r in found.items() if i in narrow}
    names = ", ".join(sorted(known[i].name for i in found)[:8])
    return Scope(_with_relatives(found, known), [{"id": i, "name": known[i].name, "reason": r} for i, r in found.items()],
                 f"The objective was linked to: {names}.")


def _quoted(items: list[str]) -> str:
    return ", ".join(f"“{x}”" for x in items[:6])


def personas_in(objective: str) -> list[str]:
    """Kinds of people that the objective itself names."""
    text = objective.lower()
    return [p for p, names in PERSONA_WORDS.items() if any(re.search(rf"\b{re.escape(n)}\b", text) for n in names.split())]
