"""What kind of application this is. Each file in domains/ holds the words, the usual risks and the usual rules of one kind.

The words are English, as identifiers in code mostly are. An application that uses other words, or words of several kinds, is
`unknown`: then nothing specific is assumed and the general techniques apply. A wrong domain would be worse than none.
"""

import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

from omniqa_contracts.naming import singular, words
from omniqa_contracts.quality import Dimension
from pydantic import BaseModel, ConfigDict, Field

UNKNOWN = "unknown"
STRONG, WEAK = 3.0, 1.0
MIN_SCORE, MIN_TERMS, MIN_STRONG = 9.0, 4, 2
LEAD, RATIO = 3.0, 1.4  # over the second best
# A word beside one of these is about something else: sort order, user account, load balance.
_ELSEWHERE = {"order": {"sort", "by", "display", "index", "column", "in"}, "account": {"user", "my", "test"}, "class": {"css", "style", "name"},
              "course": {"of"}, "balance": {"load"}, "message": {"error", "success", "flash", "help"}, "story": {"user"}, "model": {"data", "view", "base"},
              "token": {"csrf", "access", "refresh", "auth", "reset", "session", "xsrf"}, "event": {"click", "listener"}, "post": {"http"},
              "status": {"http"}, "source": {"data", "map"}, "share": {"file"}, "category": {"error"}, "lead": {"team", "tech"},
              "document": {"root"}, "follow": {"up"}, "record": {"dn", "dns"}, "module": {"node"}}


class RiskPattern(BaseModel):
    """Something that often goes wrong in applications of one kind. A question to test, never a finding."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str
    title: str
    question: str
    applies_to: tuple[str, ...] = Field(description="Words in the names of features, routes or fields that it is about")
    techniques: tuple[str, ...]
    dimension: Dimension

    @property
    def words(self) -> tuple[str, ...]:
        return self.applies_to


class TypicalRule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str
    statement: str
    applies_to: tuple[str, ...]


class Domain(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    key: str
    name: str
    strong: tuple[str, ...]
    weak: tuple[str, ...]
    risks: tuple[RiskPattern, ...]
    typical_rules: tuple[TypicalRule, ...]


@cache
def domains() -> dict[str, Domain]:
    found = [Domain(**json.loads(p.read_text(encoding="utf-8"))) for p in sorted((Path(__file__).parent / "domains").glob("*.json"))]
    return {d.key: d for d in found}


@dataclass(frozen=True)
class Signal:
    """One name or short text that the application uses."""

    kind: str  # api | model | page | form | text
    text: str
    where: str  # shown to people, for example "POST /orders"


@dataclass
class Match:
    domain: str = UNKNOWN
    confidence: str = "low"
    basis: list[str] = field(default_factory=list)
    scores: dict[str, float] = field(default_factory=dict)


def terms(text: str) -> set[tuple[str, ...]]:
    """Runs of one to three words, in the singular."""
    own = [singular(w) for w in words(text)]
    out = set()
    for size in (1, 2, 3):
        for i in range(len(own) - size + 1):
            run = own[i:i + size]
            beside = {*own[max(0, i - 1):i], *own[i + size:i + size + 1]}
            if size == 1 and beside & _ELSEWHERE.get(run[0], set()):
                continue
            out.add(tuple(run))
    return out


def vocabulary(signals: Iterable[Signal]) -> dict[tuple[str, ...], dict[str, list[str]]]:
    """term -> kind of signal -> where it was seen"""
    out: dict[tuple[str, ...], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for s in signals:
        for t in terms(s.text):
            places = out[t][s.kind]
            if len(places) < 3 and s.where not in places:
                places.append(s.where)
    return out


def recognize(signals: Iterable[Signal]) -> Match:
    seen = vocabulary(signals)
    scores: dict[str, float] = {}
    hits: dict[str, list[tuple[float, str, str]]] = {}
    strong: dict[str, int] = {}
    for d in domains().values():
        mine = []
        for value, vocabulary_ in ((STRONG, d.strong), (WEAK, d.weak)):
            for term in vocabulary_:
                found = seen.get(tuple(singular(w) for w in words(term)))
                if not found:
                    continue
                # Words on a page alone are weaker than names of routes, tables and fields.
                weight = value * (0.5 if set(found) == {"text"} else 1 + 0.25 * (len(found) - 1))
                mine.append((weight, term, next(iter(next(iter(found.values()))))))
                strong[d.key] = strong.get(d.key, 0) + (value == STRONG)
        hits[d.key], scores[d.key] = sorted(mine, reverse=True), round(sum(x[0] for x in mine), 2)
    ranked = sorted(scores.items(), key=lambda x: (-x[1], x[0]))
    (best, top), (_, second) = ranked[0], ranked[1]
    match = Match(scores={k: v for k, v in ranked if v})
    if top < MIN_SCORE or len(hits[best]) < MIN_TERMS or strong.get(best, 0) < MIN_STRONG or top - second < LEAD or top < RATIO * second:
        return match
    # Another kind with enough strong words of its own: a shop that also sells courses is not simply a shop.
    mine = {term for weight, term, _ in hits[best]}
    for key, score in ranked[1:]:
        own = {t for t in domains()[key].strong if t not in mine and any(t == term for _, term, _ in hits[key])}
        if score >= MIN_SCORE and len(hits[key]) >= MIN_TERMS and len(own) > MIN_STRONG:
            return match
    match.domain = best
    match.confidence = "high" if top >= 2 * MIN_SCORE and top >= 2 * second and strong[best] >= 4 else "medium"
    match.basis = [f"'{term}' in {where}" for _, term, where in hits[best][:8]]
    return match


def applies(applies_to: Iterable[str], seen: Iterable[tuple[str, ...]]) -> bool:
    known = set(seen)
    return any(tuple(singular(w) for w in words(x)) in known for x in applies_to)
