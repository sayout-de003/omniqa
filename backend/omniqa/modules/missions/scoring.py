"""Which ideas are worth trying next: risk x uncertainty x impact x novelty / cost. Pure functions.

Every factor is between 0 and 1 and leaves a reason in plain words, so that a person can see why an idea was chosen.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

from .techniques import Idea

WORTH_TRYING = 0.02
SAME_SUBJECT, SAME_TECHNIQUE = 0.55, 0.75  # each further idea of a round about the same thing counts for less
RISK = {"critical": 1.0, "high": 0.7, "medium": 0.4, "low": 0.2, "info": 0.1}


@dataclass(frozen=True)
class Memory:
    times: int  # runs that tried it
    outcome: str
    same_code: bool


@dataclass
class Signals:
    risk: dict[str, float] = field(default_factory=dict)  # feature key -> 0..1
    risk_reasons: dict[str, list[str]] = field(default_factory=dict)
    tested: set[str] = field(default_factory=set)  # feature keys with a passed scenario
    memory: dict[tuple[str, str], Memory] = field(default_factory=dict)  # (subject, technique)
    suspicious_subjects: set[str] = field(default_factory=set)  # from earlier rounds of this mission
    suspicious_techniques: set[str] = field(default_factory=set)
    blocked_subjects: set[str] = field(default_factory=set)


def _risk(i: Idea, s: Signals) -> float:
    key = max(i.feature_keys, key=lambda k: s.risk.get(k, 0.0), default="")
    i.reasons += s.risk_reasons.get(key, [])[:2]
    return s.risk.get(key, RISK["medium"])


def _uncertainty(i: Idea, s: Signals) -> float:
    if i.scenario_id is not None or i.last_status is not None:
        value, reason = {"passed": (0.3, "It passed the last time"), "failed": (0.95, "It failed the last time"),
                         "blocked": (0.7, "It could not be evaluated the last time")}.get(i.last_status or "", (1.0, "It has never been run"))
        i.reasons.append(reason)
        return value
    if s.tested.isdisjoint(i.feature_keys):
        i.reasons.append("Nothing in this area has passed a test yet")
        return 1.0
    return 0.8


def _novelty(i: Idea, s: Signals) -> float:
    seen = s.memory.get((i.subject, i.technique))
    if seen is None:
        i.reasons.append("Not tried before")
        return 1.0
    if seen.outcome in ("suspicious", "unstable", "refuted"):
        i.reasons.append("An earlier mission saw a problem here")
        return 0.9
    if seen.outcome == "blocked":
        return 0.5
    i.reasons.append(f"Tried in {seen.times} earlier {'run' if seen.times == 1 else 'runs'}" + ("" if seen.same_code else ", on other code"))
    return 1 / (1 + (2.0 if seen.same_code else 0.5) * seen.times)


def _earlier_rounds(i: Idea, s: Signals) -> float:
    if i.technique in ("other_way_in", "other_role_in"):
        i.reasons.append("The direct way was blocked in an earlier round")
        return 1.6
    if i.technique.startswith("vary_"):
        return 1.6
    if i.subject in s.blocked_subjects:
        return 0.35
    if i.subject in s.suspicious_subjects:
        i.reasons.append("Another idea about the same workflow failed in this mission")
        return 1.5
    if i.technique in s.suspicious_techniques:
        i.reasons.append("The same technique found a problem elsewhere in this mission")
        return 1.3
    return 1.0


def cost(i: Idea) -> float:
    """About 1 for a short scenario. A slow connection or many steps take longer."""
    return 1 + 0.04 * len(i.spec.steps) + (0.4 if i.persona == "low_bandwidth" else 0)


def score(i: Idea, s: Signals) -> float:
    i.reasons = []
    value = _risk(i, s) * _uncertainty(i, s) * i.impact * _novelty(i, s) * _earlier_rounds(i, s) / cost(i)
    return round(min(1.0, value), 4)


def pick(ideas: Iterable[Idea], signals: Signals, count: int, weight=lambda _i: 1.0) -> list[tuple[float, Idea]]:
    """The best `count` ideas, spread over subjects and techniques. Same input, same answer."""
    left = [(score(i, signals) * weight(i), i) for i in ideas]
    left = sorted((x for x in left if x[0] >= WORTH_TRYING), key=lambda x: (-x[0], x[1].spec.key))
    chosen: list[tuple[float, Idea]] = []
    subjects: dict[str, int] = {}
    techniques: dict[str, int] = {}
    while left and len(chosen) < count:
        best = max(range(len(left)), key=lambda n: left[n][0] * SAME_SUBJECT ** subjects.get(left[n][1].subject, 0)
                   * SAME_TECHNIQUE ** techniques.get(left[n][1].technique, 0))
        value, i = left.pop(best)
        chosen.append((value, i))
        subjects[i.subject] = subjects.get(i.subject, 0) + 1
        techniques[i.technique] = techniques.get(i.technique, 0) + 1
    return chosen


def combine(*parts: float) -> float:
    """Several independent reasons for risk: more than each alone, never above 1."""
    left = 1.0
    for p in parts:
        left *= 1 - max(0.0, min(1.0, p))
    return round(1 - left, 4)
