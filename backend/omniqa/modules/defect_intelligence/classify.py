"""The rules of docs/architecture/ARCHITECTURE.md, "When a failure becomes a finding". No model takes part."""

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import EvidenceLevel as E
from omniqa_contracts.enums import FailureClassification as Fail
from omniqa_contracts.enums import FindingClassification as F
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.protocol import AssertionResult, ScenarioResult
from omniqa_contracts.quality import Dimension as D

SEVERITIES = [S.INFO, S.LOW, S.MEDIUM, S.HIGH, S.CRITICAL]

_BY_CATEGORY = {
    T.SECURITY: F.SECURITY_VULNERABILITY, T.AUTHORIZATION: F.SECURITY_VULNERABILITY, T.SESSION: F.SECURITY_VULNERABILITY,
    T.ACCESSIBILITY: F.ACCESSIBILITY_DEFECT, T.VISUAL: F.VISUAL_DEFECT, T.PERFORMANCE: F.PERFORMANCE_DEGRADATION,
    T.UX: F.UX_CONCERN,
}
_BY_OBSERVATION = {
    # The other keyboard and motion checks rest on conventions, so they stay possible defects.
    "axe_violation": F.ACCESSIBILITY_DEFECT, "focus_trap": F.ACCESSIBILITY_DEFECT, "visual_diff": F.VISUAL_DEFECT, "horizontal_overflow": F.VISUAL_DEFECT,
    "broken_image": F.VISUAL_DEFECT, "overlap": F.VISUAL_DEFECT, "clipped_content": F.VISUAL_DEFECT,
    "slow_page": F.PERFORMANCE_DEGRADATION, "missing_header": F.CONFIGURATION_ISSUE,
    "app_crash": F.POTENTIAL_BUG,  # until the scenario that repeats it has failed too
    # checks. The database itself declares the first two rules, so breaking them is a fact.
    "orphaned_rows": F.CONFIRMED_BUG, "constraint_violated": F.CONFIRMED_BUG,
    # These compare the database with a convention or with models that were read from source.
    "possible_orphaned_rows": F.POTENTIAL_BUG, "duplicate_rows": F.POTENTIAL_BUG, "unexpected_nulls": F.POTENTIAL_BUG,
    "database_damaged": F.INFRASTRUCTURE_FAILURE, "invalid_index": F.CONFIGURATION_ISSUE,
    "constraint_not_validated": F.CONFIGURATION_ISSUE, "schema_drift": F.CONFIGURATION_ISSUE,
    "load_threshold": F.PERFORMANCE_DEGRADATION,
    # A static match never confirms anything. A listed package version is vulnerable, whether or not it can be exploited.
    "static_rule": F.POTENTIAL_BUG, "vulnerable_dependency": F.SECURITY_VULNERABILITY,
    "improvement": F.IMPROVEMENT,
}
# A reporter may only ask for one of these, and never for a defect.
_CLAIMABLE = {F.UX_CONCERN, F.IMPROVEMENT}

_DIMENSION = {
    T.FUNCTIONAL: D.FUNCTIONAL, T.REGRESSION: D.FUNCTIONAL, T.UI: D.FUNCTIONAL, T.WORKFLOW: D.FUNCTIONAL, T.NEGATIVE: D.FUNCTIONAL,
    T.BOUNDARY: D.FUNCTIONAL, T.COMPATIBILITY: D.FUNCTIONAL, T.INTEGRATION: D.INTEGRATION, T.API: D.INTEGRATION,
    T.ACCESSIBILITY: D.ACCESSIBILITY, T.VISUAL: D.VISUAL, T.SECURITY: D.SECURITY, T.AUTHORIZATION: D.SECURITY, T.SESSION: D.SECURITY,
    T.PERFORMANCE: D.PERFORMANCE, T.RELIABILITY: D.RELIABILITY, T.CONCURRENCY: D.RELIABILITY, T.RESILIENCE: D.RELIABILITY,
    T.DATA_INTEGRITY: D.DATA_INTEGRITY, T.EXPLORATORY: D.EXPLORATORY, T.BUSINESS_LOGIC: D.BUSINESS_LOGIC, T.UX: D.UX,
}
# These say more about the kind of quality than a business rule does, so a rule key does not move them.
_OWN_DIMENSION = {D.SECURITY, D.ACCESSIBILITY, D.VISUAL, D.PERFORMANCE, D.UX}
_DIMENSION_OF_KIND = {
    **dict.fromkeys(["axe_violation", "focus_trap", "motion_not_reduced"], D.ACCESSIBILITY),
    **dict.fromkeys(["visual_diff", "horizontal_overflow", "broken_image", "overlap", "clipped_content", "clipped_text",
                     "covered_control"], D.VISUAL),
    **dict.fromkeys(["slow_page", "layout_shift", "load_threshold", "invalid_index"], D.PERFORMANCE),
    **dict.fromkeys(["missing_header", "insecure_cookie", "static_rule", "vulnerable_dependency"], D.SECURITY),
    **dict.fromkeys(["orphaned_rows", "possible_orphaned_rows", "constraint_violated", "constraint_not_validated", "duplicate_rows",
                     "unexpected_nulls", "schema_drift", "database_damaged"], D.DATA_INTEGRITY),
    **dict.fromkeys(["app_crash"], D.RELIABILITY), "improvement": D.PRODUCT,
}
_DIMENSION_OF_CLASS = {
    F.SECURITY_VULNERABILITY: D.SECURITY, F.PERFORMANCE_DEGRADATION: D.PERFORMANCE, F.VISUAL_DEFECT: D.VISUAL,
    F.ACCESSIBILITY_DEFECT: D.ACCESSIBILITY, F.UX_CONCERN: D.UX, F.IMPROVEMENT: D.PRODUCT,
}


def dimension(*, category: str | None = None, rule_keys: Iterable[str] = (), kind: str = "", classification: str = "",
              claimed: Any = None) -> str:
    """The one quality dimension of a scenario, an observation or a finding. Each has exactly one, so nothing counts twice."""
    if claimed in set(D):
        return D(claimed)
    if kind:
        if kind.startswith("ux_"):
            return D.UX
        if kind in _DIMENSION_OF_KIND:
            return _DIMENSION_OF_KIND[kind]
    elif category in set(T):
        own = _DIMENSION[T(category)]
        return D.BUSINESS_LOGIC if any(rule_keys) and own not in _OWN_DIMENSION else own
    return _DIMENSION_OF_CLASS.get(classification, D.FUNCTIONAL)


def failed_assertions(r: ScenarioResult) -> list[AssertionResult]:
    return [a for a in r.assertions if a.passed is False]


def is_application_failure(status: str, failure_classification: str | None, result: ScenarioResult) -> bool:
    """A locator that was not found, a failed login or a worker fault says nothing about the application."""
    return status == "failed" and failure_classification in (None, Fail.APPLICATION_FAILURE) and bool(failed_assertions(result))


def fingerprint(text: str) -> str:
    """Stable across runs: numbers, addresses and quoted values are removed."""
    text = re.sub(r"https?://\S+|0x[0-9a-f]+|\d+|'[^']*'|\"[^\"]*\"", "#", text.lower())
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()[:16]


def lead_assertion(failed: list[AssertionResult]) -> AssertionResult:
    order = {"universal": 0, "specified": 0, "heuristic": 1}
    return min(failed, key=lambda a: (order[a.assertion.oracle], -SEVERITIES.index(a.assertion.severity_if_failed), a.step_index))


def server_errors(r: ScenarioResult) -> list[dict[str, Any]]:
    return [x for x in r.failed_requests if int(x.get("status") or 0) >= 500]


def scenario_finding_key(scenario_key: str, r: ScenarioResult) -> str:
    """Scenarios that fail for one reason share one finding: the same failing route, or the same script error."""
    lead = lead_assertion(failed_assertions(r)).assertion
    errors = server_errors(r)
    if errors and lead.kind in ("no_server_error", "http_status", "state_changed"):
        return server_error_key(errors[0].get("method"), errors[0].get("route") or errors[0].get("url"))
    if lead.kind == "no_console_error" and r.console_errors:
        return f"js:{fingerprint(r.console_errors[0].splitlines()[0])}"
    if lead.kind in ("submit_accepted", "record_found") and scenario_key.startswith("form."):
        return f"{lead.kind}:{scenario_key.rsplit('.', 1)[0]}"  # every scenario of this form stops at the same point
    if scenario_key.startswith("obs."):
        return f"obs:{scenario_key[4:]}"
    return f"scenario:{scenario_key}"


def server_error_key(method: Any, route: Any) -> str:
    from ..knowledge_graph.paths import endpoint_key

    return f"server_error:{endpoint_key(str(method or 'GET'), str(route or '/'))}"


@dataclass
class Verdict:
    classification: str
    severity: str
    confidence: str
    evidence_level: str


def judge(category: str, failed: list[AssertionResult], *, reproduced: int, attempted: int, passed_before: bool) -> Verdict:
    """`reproduced` counts reproduction runs that failed the same way; `attempted` those that could be evaluated."""
    lead = lead_assertion(failed)
    severity = max((a.assertion.severity_if_failed for a in failed if a.assertion.oracle == lead.assertion.oracle or a is lead),
                   key=SEVERITIES.index)
    if lead.evidence_level == E.AI_INTERPRETATION:
        return Verdict(F.UNVERIFIED, severity, C.LOW, E.AI_INTERPRETATION)
    if attempted and not reproduced:
        return Verdict(F.FLAKY_TEST, S.LOW, C.MEDIUM, lead.evidence_level)
    if not attempted:
        return Verdict(F.POTENTIAL_BUG, severity, C.LOW, lead.evidence_level)
    if lead.assertion.oracle == "heuristic":
        return Verdict(F.UX_CONCERN if category == T.UX else F.POTENTIAL_BUG, severity, C.MEDIUM, lead.evidence_level)
    # A 5xx found by a security scenario is a bug, not in itself a vulnerability.
    generic = lead.assertion.kind in ("no_server_error", "no_console_error")
    specific = None if generic else _BY_CATEGORY.get(T(category))
    return Verdict(specific or (F.REGRESSION if passed_before else F.CONFIRMED_BUG), severity, C.HIGH, lead.evidence_level)


def judge_observation(kind: str, severity: str, level: str, confidence: str | None = None, claimed: Any = None) -> Verdict:
    """`confidence` is the reporter's own and can only lower the result. `claimed` is the classification that a reporter
    asks for; only advice and usability concerns are accepted."""
    if kind == "improvement" or claimed == F.IMPROVEMENT:  # advice, also from a model; it never counts as a defect
        return Verdict(F.IMPROVEMENT, min(severity, S.LOW, key=SEVERITIES.index),
                       C.LOW if C.LOW == confidence or level == E.AI_INTERPRETATION else C.MEDIUM, level)
    if kind == "static_rule":
        return Verdict(F.POTENTIAL_BUG, severity, C.LOW if confidence == C.LOW else C.MEDIUM, level)
    if level == E.AI_INTERPRETATION:
        return Verdict(F.UNVERIFIED, severity, C.LOW, level)
    if claimed in _CLAIMABLE or kind.startswith("ux_"):
        return Verdict(F.UX_CONCERN, severity, C.LOW if confidence == C.LOW else C.MEDIUM, level)
    known = _BY_OBSERVATION.get(kind)
    # These come from a rule or a measurement. Anything else was seen once and still has to be reproduced.
    return Verdict(known or F.POTENTIAL_BUG, severity, C.HIGH if known and level == E.DETERMINISTIC else C.MEDIUM, level)


# ---------------------------------------------------------------- explanation
def causes(found: dict[str, Any], *, expected: str, actual: str, title: str, reproduced: bool) -> dict[str, Any]:
    """Keeps apart what was seen, what caused it, and what may have caused it. A cause is confirmed only when the
    application's own error names the line and the failure happened again. Safe to repeat."""
    out = {k: v for k, v in found.items() if k not in ("symptom", "confirmed_cause", "possible_causes")}
    cause = {k: found[k] for k in ("text", "evidence_level", "confidence", "basis") if k in found}
    confirmed = bool(cause.get("text")) and reproduced and cause.get("evidence_level") == E.RUNTIME and cause.get("confidence") == C.HIGH
    seen = f"Expected {expected}, but got {actual}." if expected and actual else actual or title
    return out | {"symptom": seen[:1000], "confirmed_cause": cause if confirmed else None,
                  "possible_causes": [cause] if cause.get("text") and not confirmed else []}


_ORIGIN = {"user_specified": "that a person stated", "source_derived": "that the source code states",
           "observed": "that was only observed, not confirmed", "inferred": "that was only inferred, not confirmed"}


def impact(*, severity: str, classification: str, category: str | None = None, feature: str = "", feature_risk: str = "",
           rules: Iterable[tuple[str, str, str]] = ()) -> str:
    """Only what stored facts support, else empty. `rules` holds (statement, provenance, status)."""
    out = []
    for statement, provenance, status in list(rules)[:3]:
        origin = "that a person confirmed" if status == "confirmed" else _ORIGIN.get(provenance, "that is not confirmed")
        out.append(f"It goes against a rule {origin}: \"{' '.join(statement.split())[:300]}\".")
    if classification == F.SECURITY_VULNERABILITY and category == T.AUTHORIZATION:
        out.append("Someone without the right can reach what the check protects.")
    if feature:
        risk = f", an area of {feature_risk} risk" if feature_risk in (S.CRITICAL, S.HIGH) else ""
        out.append(f"It affects {feature}{risk}.")
    if out and severity in (S.CRITICAL, S.HIGH):
        out.append(f"The failed check has {severity} severity.")
    return " ".join(out)
