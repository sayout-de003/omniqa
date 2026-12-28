"""Is this version ready? A policy of separate rules, each with pass, fail or unknown. Unknown is never a pass."""

from dataclasses import dataclass, field
from typing import Any

from omniqa_contracts.quality import Dimension as D
from omniqa_contracts.quality import DimensionStatus as Status
from pydantic import BaseModel, ConfigDict, Field

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"


class ReadinessRules(BaseModel):
    """A rule that is false or null is not evaluated."""

    model_config = ConfigDict(extra="forbid")
    no_open_critical_security: bool = True
    no_confirmed_critical_defects: bool = True
    critical_rules_tested: bool = Field(True, description="Rules that a person confirmed, and rules of critical features")
    critical_workflows_covered: bool = True
    min_evidence_percent: float | None = Field(90, ge=0, le=100, description="Of the tests with a result, how many have a stored file")
    max_regressions: int | None = Field(0, ge=0)
    max_performance_defects: int | None = Field(0, ge=0, description="Open ones of medium severity or higher")
    max_largest_paint_ms: float | None = Field(None, gt=0, description="Slowest page of the run")
    max_accessibility_defects: int | None = Field(0, ge=0, description="Open ones of medium severity or higher")
    untested_areas_disclosed: bool = True


@dataclass
class ReadinessFacts:
    critical_security: list[str] = field(default_factory=list)
    critical_defects: list[str] = field(default_factory=list)
    rules_total: int = 0
    rules_untested: list[str] = field(default_factory=list)
    rules_broken: list[str] = field(default_factory=list)
    rules_for_people: list[str] = field(default_factory=list)  # no automatic check exists for them
    workflows_total: int = 0
    workflows_failed: list[str] = field(default_factory=list)
    workflows_missing: list[str] = field(default_factory=list)  # neither a result nor an explicit reason
    workflows_blocked: list[str] = field(default_factory=list)  # with the reason
    evaluated: int = 0
    with_evidence: int = 0
    regressions: list[str] | None = None  # None = nothing to compare with
    performance_defects: int = 0
    accessibility_defects: int = 0
    slowest_paint_ms: float | None = None
    features_total: int = 0
    features_untested: list[str] = field(default_factory=list)


def _some(items: list[str]) -> str:
    return "; ".join(" ".join(x.split())[:200] for x in items[:5]) + (f"; and {len(items) - 5} more" if len(items) > 5 else "")


def evaluate(policy: ReadinessRules, x: ReadinessFacts, dimensions: list[dict[str, Any]]) -> dict[str, Any]:
    """{ready: true | false | null, rules: [{key, description, result, detail}]}"""
    status = {d["dimension"]: d["status"] for d in dimensions}
    rules: list[dict[str, str]] = []

    def rule(key: str, description: str, result: str, detail: str = "") -> None:
        rules.append({"key": key, "description": description, "result": result, "detail": detail})

    def absent(*names: str) -> bool:
        """Nothing gave a result, so finding no defect shows nothing."""
        return any(status.get(n, Status.NOT_TESTED) in (Status.NOT_TESTED, Status.BLOCKED) for n in names)

    if policy.no_open_critical_security:
        bad = x.critical_security
        rule("no_open_critical_security", "No open critical security finding",
             FAIL if bad else UNKNOWN if absent(D.SECURITY) else PASS, _some(bad) or ("Security was not tested." if absent(D.SECURITY) else ""))
    if policy.no_confirmed_critical_defects:
        bad = x.critical_defects
        rule("no_confirmed_critical_defects", "No open confirmed critical defect", FAIL if bad else PASS if x.evaluated else UNKNOWN,
             _some(bad) or ("" if x.evaluated else "No test gave a result."))
    if policy.critical_rules_tested:
        if x.rules_broken or x.rules_untested:
            detail = [f"Broken: {r}" for r in x.rules_broken] + [f"Not tested: {r}" for r in x.rules_untested]
            rule("critical_rules_tested", "Every critical business rule was tested and held", FAIL, _some(detail))
        elif x.rules_for_people:
            rule("critical_rules_tested", "Every critical business rule was tested and held", UNKNOWN,
                 f"Only a person can check: {_some(x.rules_for_people)}")
        else:
            rule("critical_rules_tested", "Every critical business rule was tested and held", PASS if x.rules_total else UNKNOWN,
                 f"{x.rules_total} rules" if x.rules_total else "No critical rule is known. Confirm the rules that matter most.")
    if policy.critical_workflows_covered:
        detail = [f"Failed: {w}" for w in x.workflows_failed] + [f"Not tested: {w}" for w in x.workflows_missing]
        blocked = f"Blocked on purpose: {_some(x.workflows_blocked)}" if x.workflows_blocked else ""
        text = "Every critical workflow was tested and works, or is blocked for a stated reason"
        if detail:
            rule("critical_workflows_covered", text, FAIL, _some(detail))
        elif not x.workflows_total or len(x.workflows_blocked) == x.workflows_total:
            rule("critical_workflows_covered", text, UNKNOWN, blocked or "No critical workflow is known.")
        else:
            rule("critical_workflows_covered", text, PASS, blocked)
    if policy.min_evidence_percent is not None:
        share = 100 * x.with_evidence / x.evaluated if x.evaluated else None
        rule("min_evidence_percent", f"At least {policy.min_evidence_percent:g}% of the test results have stored evidence",
             UNKNOWN if share is None else PASS if share >= policy.min_evidence_percent else FAIL,
             "No test gave a result." if share is None else f"{x.with_evidence} of {x.evaluated}")
    if policy.max_regressions is not None:
        found = x.regressions
        rule("max_regressions", f"At most {policy.max_regressions} tests fail that passed before",
             UNKNOWN if found is None else PASS if len(found) <= policy.max_regressions else FAIL,
             "There is no earlier run to compare with." if found is None else _some(found))
    for key, limit, count, name, label in (
            ("max_performance_defects", policy.max_performance_defects, x.performance_defects, D.PERFORMANCE, "performance"),
            ("max_accessibility_defects", policy.max_accessibility_defects, x.accessibility_defects, D.ACCESSIBILITY, "accessibility")):
        if limit is not None:
            rule(key, f"At most {limit} open {label} defects", FAIL if count > limit else UNKNOWN if absent(name) else PASS,
                 f"{count} open" if count else f"{label.capitalize()} was not tested." if absent(name) else "")
    if policy.max_largest_paint_ms is not None:
        got = x.slowest_paint_ms
        rule("max_largest_paint_ms", f"Every page shows its main content within {policy.max_largest_paint_ms:g} ms",
             UNKNOWN if got is None else PASS if got <= policy.max_largest_paint_ms else FAIL,
             "No page speed was measured." if got is None else f"The slowest page took {got:.0f} ms")
    if policy.untested_areas_disclosed:
        gaps = [d["name"] for d in dimensions if d["status"] in (Status.NOT_TESTED, Status.BLOCKED)]
        silent = [d["name"] for d in dimensions if d["status"] != Status.VERIFIED and not d["reasons"]]
        told = ([f"Not tested: {', '.join(gaps)}"] if gaps else []) + (
            [f"Features without a test: {_some(x.features_untested)}"] if x.features_untested else [])
        rule("untested_areas_disclosed", "What was not tested is known and listed",
             FAIL if silent else PASS if x.features_total else UNKNOWN,
             f"No reason is given for: {', '.join(silent)}" if silent else ". ".join(told) if x.features_total
             else ". ".join(["No feature is known, so it is not known what is missing", *told]))
    results = {r["result"] for r in rules}
    return {"ready": False if FAIL in results else None if UNKNOWN in results or not rules else True, "rules": rules}
