"""The arithmetic of docs/architecture/QUALITY_INDEX.md. Nothing here reads the database.

What was not tested adds nothing. So a check that did not run can never give a higher number than the same check passing."""

import math
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from omniqa_contracts.quality import Dimension as D
from omniqa_contracts.quality import DimensionStatus as Status

REGRESSION = "regression"  # the share of scenarios that could be compared with an earlier run; not a dimension
WEIGHTS: dict[str, float] = {
    D.FUNCTIONAL: 15, D.BUSINESS_LOGIC: 15, D.SECURITY: 15, D.DATA_INTEGRITY: 6, D.RELIABILITY: 6, D.UX: 12, D.VISUAL: 8,
    D.PERFORMANCE: 8, D.ACCESSIBILITY: 7, D.INTEGRATION: 5, REGRESSION: 3}
# Checks with a result that a dimension needs before its result means something. A judgement, not a measurement.
ENOUGH: dict[str, int] = {
    D.FUNCTIONAL: 10, D.BUSINESS_LOGIC: 5, D.SECURITY: 5, D.EXPLORATORY: 5, D.DATA_INTEGRITY: 3, D.RELIABILITY: 3, D.UX: 3, D.VISUAL: 3,
    D.PERFORMANCE: 3, D.ACCESSIBILITY: 3, D.INTEGRATION: 3, D.PRODUCT: 1}
RISK = {"critical": 8.0, "high": 4.0, "medium": 2.0, "low": 1.0, "info": 0.5}
LOSS = {"critical": 0.6, "high": 0.3, "medium": 0.1, "low": 0.03, "info": 0.0}
CERTAINTY = {"high": 1.0, "medium": 0.6, "low": 0.3}
CAPS = {"critical": 50.0, "high": 80.0}  # the index with an open confirmed defect of this severity is at most this
UNKNOWN_BREADTH = 0.5
MIN_COVERAGE = 0.3
VERIFIED_COVERAGE = 0.9
GROUPS = {"technical": (D.FUNCTIONAL, D.SECURITY, D.DATA_INTEGRITY, D.RELIABILITY, D.PERFORMANCE, D.INTEGRATION),
          "business": (D.BUSINESS_LOGIC,), "user_experience": (D.UX, D.VISUAL, D.ACCESSIBILITY)}
NAMES = {
    D.FUNCTIONAL: "Functional correctness", D.BUSINESS_LOGIC: "Business logic", D.EXPLORATORY: "Exploration", D.UX: "User experience",
    D.VISUAL: "Visual quality", D.SECURITY: "Security", D.PERFORMANCE: "Performance", D.ACCESSIBILITY: "Accessibility",
    D.DATA_INTEGRITY: "Data integrity", D.INTEGRATION: "Integration", D.RELIABILITY: "Reliability", D.PRODUCT: "Fit for its purpose",
    REGRESSION: "Regression coverage"}


@dataclass
class Defect:
    title: str
    severity: str
    confidence: str
    confirmed: bool


@dataclass
class Tally:
    """What one run did for one dimension."""

    dimension: str
    passed: int = 0
    failed: int = 0
    flaky: int = 0
    blocked: int = 0
    won: float = 0  # risk weight of the passed checks
    judged: float = 0  # risk weight of all checks with a result
    breadth: float | None = None  # share of the known features or rules that were tested
    breadth_text: str = ""
    why_blocked: Counter = field(default_factory=Counter)
    blocked_critical: bool = False
    defects: list[Defect] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    extra: dict[str, int] = field(default_factory=dict)
    for_people: bool = False  # no automatic check can settle it, so it is never "verified"

    def add(self, outcome: str, risk: str = "medium", why: str = "") -> None:
        """outcome: passed | failed | flaky | blocked"""
        setattr(self, outcome, getattr(self, outcome) + 1)
        if outcome in ("passed", "failed"):
            self.judged += RISK.get(risk, 2.0)
            self.won += RISK.get(risk, 2.0) if outcome == "passed" else 0
        elif outcome == "blocked":
            self.why_blocked[" ".join(why.split())[:200] or "No reason was recorded."] += 1
            self.blocked_critical |= risk == "critical"

    @property
    def evaluated(self) -> int:
        return self.passed + self.failed

    @property
    def planned(self) -> int:
        return self.evaluated + self.flaky + self.blocked


def coverage(t: Tally) -> float:
    if not t.evaluated:
        return 0.0
    breadth = 1.0 if t.breadth is None else min(1.0, max(0.0, t.breadth))
    return t.evaluated / t.planned * min(1.0, t.evaluated / ENOUGH[t.dimension]) * breadth


def score(t: Tally) -> float | None:
    """0..100, only about what was tested. The worse of the pass share and the open defects, so that a failed check and
    the finding it led to are not both subtracted."""
    if not t.evaluated:
        return None
    left = math.prod(1 - LOSS.get(d.severity, 0) * CERTAINTY.get(d.confidence, 0.3) for d in t.defects)
    return 100 * min(t.won / t.judged, left)


def _count(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _titles(defects: list[Defect]) -> str:
    order = list(RISK)
    ranked = sorted(defects, key=lambda d: order.index(d.severity) if d.severity in order else 9)
    more = f", and {len(ranked) - 3} more" if len(ranked) > 3 else ""
    return "; ".join(f"{' '.join(d.title.split())[:150]} ({d.severity})" for d in ranked[:3]) + more


def judge(t: Tally, weight: float) -> dict[str, Any]:
    """One entry of QualityAssessment.dimensions."""
    cover, value = coverage(t), score(t)
    confirmed = [d for d in t.defects if d.confirmed and d.severity != "info"]
    possible = [d for d in t.defects if not d.confirmed and d.severity != "info"]
    enough, reasons = ENOUGH[t.dimension], []
    if confirmed:
        status = Status.ISSUES_FOUND
    elif not t.planned:
        status = Status.PARTIALLY_TESTED if t.for_people and t.extra else Status.NOT_TESTED
    elif not t.evaluated:
        status = Status.BLOCKED
    elif (cover >= VERIFIED_COVERAGE and not t.failed and not t.flaky and not possible and not t.blocked_critical and not t.for_people):
        status = Status.VERIFIED
    else:
        status = Status.PARTIALLY_TESTED

    if confirmed:
        reasons.append(f"{_count(len(confirmed), 'open defect')}: {_titles(confirmed)}.")
    if possible:
        reasons.append(f"{_count(len(possible), 'possible defect')} still {'needs' if len(possible) == 1 else 'need'} a look: {_titles(possible)}.")
    if not t.planned:
        reasons.append("Nothing in this run tested it.")
    elif not t.evaluated:
        reasons.append(f"{_count(t.planned, 'check')} planned, and none gave a result.")
    else:
        reasons.append(f"{t.passed} of {_count(t.evaluated, 'check')} with a result passed.")
        if t.evaluated < enough:
            reasons.append(f"At least {enough} checks with a result are needed to call it verified.")
        if t.failed and not t.defects:
            reasons.append(f"{_count(t.failed, 'check')} failed.")
    if t.flaky:
        reasons.append(f"{_count(t.flaky, 'check')} gave different results when repeated, so they count as no result.")
    for why, n in t.why_blocked.most_common(3):
        reasons.append(f"{_count(n, 'check')} gave no result: {why}")
    if t.breadth_text:
        reasons.append(t.breadth_text)
    reasons += t.notes
    return {"dimension": str(t.dimension), "name": NAMES[t.dimension], "status": str(status), "score": None if value is None else round(value, 1),
            "coverage": round(cover, 3), "weight": weight, "reasons": reasons,
            "counts": {"planned": t.planned, "passed": t.passed, "failed": t.failed, "flaky": t.flaky, "blocked": t.blocked,
                       "defects": len(confirmed), "possible_defects": len(possible), **t.extra}}


def combine(parts: Iterable[tuple[float, float, float | None]]) -> tuple[float | None, float]:
    """(weight, coverage, score) of each part -> (number, coverage). None: too little was tested for a number."""
    parts = list(parts)
    total = sum(w for w, _, _ in parts)
    if total <= 0:
        return None, 0.0
    covered = sum(w * c for w, c, _ in parts) / total
    if covered < MIN_COVERAGE:
        return None, round(covered, 3)
    return round(sum(w * c * (s or 0) for w, c, s in parts) / total, 1), round(covered, 3)


def cap(defects: Iterable[Defect]) -> tuple[float, str]:
    severities = {d.severity for d in defects if d.confirmed}
    for severity, limit in CAPS.items():
        if severity in severities:
            return limit, f"An open {severity} defect limits the index to {limit:g}."
    return 100.0, ""


def overall(tallies: dict[str, Tally], weights: dict[str, float], regression: tuple[float, float | None]) -> dict[str, Any]:
    """{index, coverage, scores}. `regression` is (coverage, score)."""
    parts = {k: (weights.get(k, 0.0), coverage(t), score(t)) for k, t in tallies.items() if k in weights}
    value, covered = combine([*parts.values(), (weights.get(REGRESSION, 0.0), *regression)])
    functional = tallies.get(D.FUNCTIONAL)
    why = ""
    if value is None:
        why = "Too little was tested for a number."
    elif functional is None or not functional.evaluated:
        value, why = None, "No functional check gave a result, so there is no number."
    limit, limited = cap(d for t in tallies.values() for d in t.defects)
    if value is not None and value > limit:
        value, why = limit, limited
    scores: dict[str, Any] = {}
    for name, members in GROUPS.items():
        got, share = combine(parts[k] for k in members if k in parts)
        top, _ = cap(d for k in members if k in tallies for d in tallies[k].defects)
        scores[name] = {"score": None if got is None else min(got, top), "coverage": share}
    scores[REGRESSION] = {"score": None if regression[1] is None else round(regression[1], 1), "coverage": round(regression[0], 3)}
    return {"index": value, "coverage": covered, "scores": scores | {"note": why, "weights": dict(weights)}}
