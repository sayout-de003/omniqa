"""The rules of docs/architecture/ARCHITECTURE.md, "When a failure becomes a finding". No model takes part."""

import hashlib
import re
from dataclasses import dataclass
from typing import Any

from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import EvidenceLevel as E
from omniqa_contracts.enums import FailureClassification as Fail
from omniqa_contracts.enums import FindingClassification as F
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.protocol import AssertionResult, ScenarioResult

SEVERITIES = [S.INFO, S.LOW, S.MEDIUM, S.HIGH, S.CRITICAL]

_BY_CATEGORY = {
    T.SECURITY: F.SECURITY_VULNERABILITY, T.AUTHORIZATION: F.SECURITY_VULNERABILITY, T.SESSION: F.SECURITY_VULNERABILITY,
    T.ACCESSIBILITY: F.ACCESSIBILITY_DEFECT, T.VISUAL: F.VISUAL_DEFECT, T.PERFORMANCE: F.PERFORMANCE_DEGRADATION,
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
}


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
        return Verdict(F.POTENTIAL_BUG, severity, C.MEDIUM, lead.evidence_level)
    # A 5xx found by a security scenario is a bug, not in itself a vulnerability.
    generic = lead.assertion.kind in ("no_server_error", "no_console_error")
    specific = None if generic else _BY_CATEGORY.get(T(category))
    return Verdict(specific or (F.REGRESSION if passed_before else F.CONFIRMED_BUG), severity, C.HIGH, lead.evidence_level)


def judge_observation(kind: str, severity: str, level: str, confidence: str | None = None) -> Verdict:
    """`confidence` is the reporter's own and can only lower the result."""
    if kind == "static_rule":
        return Verdict(F.POTENTIAL_BUG, severity, C.LOW if confidence == C.LOW else C.MEDIUM, level)
    if level == E.AI_INTERPRETATION:
        return Verdict(F.UNVERIFIED, severity, C.LOW, level)
    known = _BY_OBSERVATION.get(kind)
    # These come from a rule or a measurement. Anything else was seen once and still has to be reproduced.
    return Verdict(known or F.POTENTIAL_BUG, severity, C.HIGH if known and level == E.DETERMINISTIC else C.MEDIUM, level)
