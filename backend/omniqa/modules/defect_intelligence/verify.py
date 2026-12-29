"""A second look at every finding, by code that did not produce it.

The producer (service.py) asks "did a check fail, and fail again?". This module asks "could that be our own mistake, or be
right?". It reads the stored results again and compares them with what a person said, with the rules and with the
documentation. It can lower a classification or a confidence and never raises one. The outcome is in
`finding.verification`: {verdict, checks: [{name, passed, detail}], run_id, before, opinion, reviews}. `passed` is None when a
question could not be answered, which is said and never counted for or against the finding.
"""

import json
import operator
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import EvidenceLevel, EvidenceType, ExecutionResultStatus
from omniqa_contracts.enums import FindingClassification as F
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.protocol import AssertionResult, ScenarioResult
from omniqa_contracts.quality import BINDING
from omniqa_contracts.scenario import (
    Click,
    Fault,
    Fill,
    FindRecord,
    HttpRequest,
    Login,
    Navigate,
    Press,
    ScenarioSpec,
    Select,
    UseSession,
    http_requests,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import AppError
from ...db.models import (
    Annotation,
    BusinessRule,
    EvidenceAsset,
    Finding,
    FindingEvidence,
    Scenario,
    ScenarioExecution,
    ScenarioVersion,
    TestRun,
)
from ..knowledge_graph.paths import area, endpoint_key, match
from . import classify

UPHELD, DOUBTFUL, REJECTED = "upheld", "doubtful", "rejected"
R = ExecutionResultStatus
SLOW_MS = 15_000
MIN_ROUTES = 3  # below this, "every request failed" can be one broken page
OUTAGE_SHARE = 0.9

_RANK = {F.EXPECTED_BEHAVIOR: 0, F.UNVERIFIED: 0, F.IMPROVEMENT: 0, F.ENVIRONMENT_FAILURE: 0, F.INFRASTRUCTURE_FAILURE: 0,
         F.FLAKY_TEST: 1, F.UX_CONCERN: 2, F.POTENTIAL_BUG: 2, F.CONFIGURATION_ISSUE: 2}  # everything else is confirmed: 3
_CONFIDENCE = [C.LOW, C.MEDIUM, C.HIGH]
_NEEDS_PROOF = {F.CONFIRMED_BUG, F.REGRESSION, F.SECURITY_VULNERABILITY}  # with a doubt they are only possible defects
_COMPARE = {"eq": operator.eq, "ne": operator.ne, "lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge}
_NUMERIC = {"http_status", "element_count", "count_success", "response_time_ms", "record_count"}
_SERVER = {"no_server_error", "http_status"}
_WAITS = {"text_visible", "element_visible", "element_enabled", "state_changed", "record_found", "submit_accepted", "field_value"}
_COUNTS = {"record_count", "element_count", "record_absent", "text_absent"}
_CONSENT = re.compile(r"\b(cookie|consent|gdpr)\w*\b", re.I)
_WORD = re.compile(r"[^\W\d_]{4,}")
_COMMON = {"this", "that", "with", "from", "when", "have", "should", "page", "does", "will", "been", "after", "before", "only",
           "they", "there", "their", "which", "expected", "failed", "intended", "because", "user", "users"}


@dataclass
class Check:
    name: str
    passed: bool | None
    detail: str
    effect: str = ""  # doubt | reject, when passed is False
    becomes: str = F.UNVERIFIED  # the classification of a rejected finding
    transient: bool = False  # about the conditions of this run, not about the application
    leaves: str = C.MEDIUM  # the most confidence that a doubt leaves
    group: str = ""  # findings of one run with the same group have one common cause


@dataclass
class RunFacts:
    """What the findings of one run have in common. Loaded once for all of them."""

    db: Session
    run: TestRun
    annotations: list[Annotation] = field(default_factory=list)
    rules: list[BusinessRule] = field(default_factory=list)
    _results: list[tuple[ScenarioExecution, ScenarioResult]] | None = None
    _specs: dict[str, ScenarioSpec] = field(default_factory=dict)
    _discovery: Any = False
    _common: dict[int, tuple[int, int]] | None = None

    @classmethod
    def load(cls, db: Session, run: TestRun) -> "RunFacts":
        return cls(db, run, list(db.scalars(select(Annotation).where(Annotation.project_id == run.project_id, Annotation.kind == "intended"))),
                   list(db.scalars(select(BusinessRule).where(BusinessRule.project_id == run.project_id))))

    def results(self) -> list[tuple[ScenarioExecution, ScenarioResult]]:
        """Every execution of the run that reached a verdict."""
        if self._results is None:
            rows = self.db.scalars(select(ScenarioExecution).where(
                ScenarioExecution.run_id == self.run.id, ScenarioExecution.status.in_([R.PASSED, R.FAILED])).order_by(ScenarioExecution.id))
            self._results = [(e, ScenarioResult.model_validate(e.result)) for e in rows if e.result]
        return self._results

    def common(self) -> dict[int, tuple[int, int]]:
        """Statuses that many unrelated operations of this run got against the expectation: status -> (failures, operations)."""
        if self._common is None:
            self._common = common_answers([r for e, r in self.results() if e.purpose == "test"
                                           and classify.is_application_failure(e.status, e.failure_classification, r)],
                                          [r for e, r in self.results() if e.purpose == "test"])
        return self._common

    def spec(self, version_id: str) -> ScenarioSpec:
        if version_id not in self._specs:
            self._specs[version_id] = ScenarioSpec.model_validate(self.db.get_one(ScenarioVersion, version_id).spec)
        return self._specs[version_id]

    def discovery(self) -> Any:
        """The DiscoveryBundle of this run, or None."""
        if self._discovery is False:
            from ..evidence.service import read_bytes

            self._discovery = None
            row = self.db.scalar(select(EvidenceAsset.id).where(EvidenceAsset.run_id == self.run.id, EvidenceAsset.type == EvidenceType.DISCOVERY_BUNDLE)
                                 .order_by(EvidenceAsset.id.desc()).limit(1))
            if row:
                from omniqa_contracts.discovery import DiscoveryBundle

                try:
                    self._discovery = DiscoveryBundle.model_validate_json(read_bytes(self.db, row))
                except (AppError, OSError, ValueError):  # expired or damaged: then this question stays open
                    self._discovery = None
        return self._discovery


@dataclass
class Attempt:
    """One failed execution, with what the server answered to everyone at that time."""

    result: ScenarioResult
    around: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------- questions about the stored result
def recorded(first: Attempt | None, files: int, own_files: int, f: Finding) -> Check:
    if first is None and not files:
        if not (f.actual or f.description):
            # A measurement of our own worker with little text is a weak record. Only a model's claim is nothing without one.
            claim = f.evidence_level == EvidenceLevel.AI_INTERPRETATION
            return Check("evidence", False, "Nothing was recorded for this finding.", "reject" if claim else "doubt")
        return Check("evidence", None, "No file is attached. The finding rests on the values that the check recorded.")
    if files and not own_files:
        return Check("evidence", None, "The attached files are from earlier runs. This run only recorded values.")
    if not files:
        return Check("evidence", True, "The failed check is stored in this run. No file is attached.")
    return Check("evidence", True, f"{own_files} files of this run belong to it.")


def _number(text: str) -> float | None:
    found = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*(?:ms)?\s*", text)
    return float(found[1]) if found else None


def compared(lead: AssertionResult) -> Check:
    """Reads the recorded values again. A check that "failed" although its values fit is our own mistake."""
    a, actual = lead.assertion, lead.actual
    if actual.lower().startswith("not evaluated"):
        return Check("comparison", False, "The check could not be evaluated, so it did not fail.", "reject")
    got = _number(actual)
    if a.kind not in _NUMERIC or got is None:
        return Check("comparison", None, "The stored values are text and cannot be compared again.")
    if a.kind == "http_status" and a.one_of:
        fits = got in a.one_of
    elif a.number is not None and a.op in _COMPARE:
        fits = _COMPARE[a.op](got, a.number)
    else:
        return Check("comparison", None, "The check has no number to compare with.")
    if fits:
        return Check("comparison", False, f"The recorded value {actual} fits the expectation, so the check should have passed.", "reject")
    return Check("comparison", True, f"The recorded value {actual} does not fit the expectation.")


def repeated(lead: AssertionResult, again: list[ScenarioResult], attempted: int) -> Check:
    if not again:
        return Check("reproduction", False, "It was not repeated with a result, so chance cannot be ruled out."
                     if not attempted else "It did not fail again.", "doubt")
    second = next((a for r in again for a in classify.failed_assertions(r)
                   if (a.step_index, a.assertion.kind) == (lead.step_index, lead.assertion.kind)), None)
    if second is None:
        return Check("reproduction", False, "The repetition failed at another check.", "doubt")
    if lead.assertion.kind == "http_status" and None not in (x := (_number(lead.actual), _number(second.actual))) and x[0] // 100 != x[1] // 100:
        return Check("reproduction", False, f"The first try got status {lead.actual}, the repetition {second.actual}.", "doubt")
    return Check("reproduction", True, "The same check failed again.")


# ---------------------------------------------------------------- one cause behind many failures
def unexpected_answer(r: ScenarioResult) -> tuple[int, str] | None:
    """(status, operation) of the refusal or error that a failed scenario ran into."""
    lead = classify.lead_assertion(classify.failed_assertions(r))
    status = None
    if lead.assertion.kind == "http_status":
        code = re.search(r"\b[1-5]\d\d\b", lead.actual)
        status = float(code[0]) if code else None
    elif lead.assertion.kind == "same_status_all":
        got = set(re.findall(r"\d{3}", lead.actual))
        status = float(got.pop()) if len(got) == 1 else None
    elif r.requests:
        status = r.requests[-1].get("status")
    if status is None or status < 400:
        return None
    asked = next((x for x in reversed(r.requests) if x.get("status") == status), None)
    url = next((s.url for s in r.steps if s.index == lead.step_index and s.url), "") or ""
    operation = endpoint_key(asked.get("method"), str(asked.get("route") or "/")) if asked else endpoint_key("GET", urlsplit(url).path) if url else ""
    return int(status), operation


def common_answers(failed: list[ScenarioResult], tested: list[ScenarioResult]) -> dict[int, tuple[int, int]]:
    """One broken sign-in or gateway makes many scenarios fail with one answer. A few 5xx on separate routes are not that:
    outside of 401 and 407 the answer must also have hit at least half of everything that was tested."""
    seen: dict[int, list[str]] = {}
    for r in failed:
        if found := unexpected_answer(r):
            seen.setdefault(found[0], []).append(found[1])
    everything = {endpoint_key(r.requests[-1].get("method"), str(r.requests[-1].get("route") or "/")) for r in tested if r.requests}
    out = {}
    for status, operations in seen.items():
        distinct = {o for o in operations if o}
        areas = {area(o.partition(" ")[2])[0] for o in distinct}
        few, unrelated = (3, 2) if status in (401, 407) else (5, 3)
        if len(operations) >= few and len(areas) >= unrelated and (status in (401, 407) or len(distinct) * 2 >= len(everything)):
            out[status] = (len(operations), len(distinct))
    return out


def common_cause(first: ScenarioResult, common: dict[int, tuple[int, int]]) -> Check:
    found = unexpected_answer(first)
    if not found or found[0] not in common:
        return Check("common_cause", True, "The answer is not shared by many unrelated operations of this run.")
    failures, operations = common[found[0]]
    suspect = " The sign-in of the test is the first suspect." if found[0] in (401, 407) else ""
    return Check("common_cause", False, f"{failures} scenarios on {operations} different operations of this run failed with status {found[0]}. "
                 f"That points to one common cause and not to a defect of each.{suspect}", "doubt", transient=True, leaves=C.LOW,
                 group=f"status:{found[0]}")


# ---------------------------------------------------------------- could the test be the cause?
def own_steps(spec: ScenarioSpec, first: ScenarioResult, lead: AssertionResult) -> Check:
    """An optional step that did not work leaves the page in another state than the later checks assume."""
    if lead.assertion.oracle != "universal":
        for s in first.steps:
            if s.index < min(lead.step_index, len(spec.steps)) and s.error and s.status in (R.SKIPPED, R.BLOCKED):
                if isinstance(spec.steps[s.index].do, Fill | Select | Click | Press | Login):
                    return Check("own_steps", False, f"The test's own step {s.index + 1} ({s.title}) did not work before the check.", "doubt")
    return Check("own_steps", True, "The test's own earlier steps worked.")


def _injected(steps: Iterable[Any], request: dict[str, Any]) -> bool:
    path = urlsplit(str(request.get("url") or request.get("route") or "")).path
    for fault in steps:
        pattern = ".*".join(re.escape(x) for x in fault.url_pattern.split("*"))
        status = {"error_500": 500, "error_503": 503}.get(fault.answer)
        if status == request.get("status") and (not fault.method or fault.method.upper() == str(request.get("method")).upper()) and (
                re.search(pattern, path) or re.search(pattern, str(request.get("route") or ""))):
            return True
    return False


def own_fault(spec: ScenarioSpec, first: ScenarioResult, lead: AssertionResult) -> Check | None:
    faults = [s.do for s in spec.steps[:lead.step_index + 1] if isinstance(s.do, Fault)]
    if not faults:
        return None
    errors = classify.server_errors(first)
    if lead.assertion.kind in _SERVER and errors and all(_injected(faults, x) for x in errors):
        return Check("injected_fault", False, "The test itself replaced this answer with an error. The server did not send it.", "reject")
    return Check("injected_fault", True, "The test replaced an answer on purpose, and the failed check is about the reaction of the page.")


def session(spec: ScenarioSpec, attempts: list[Attempt], lead: AssertionResult) -> Check:
    about_sign_in = spec.category == T.SESSION or (spec.feature_key or "").startswith("auth.")
    if role_at(spec, lead.step_index) != "guest" and not about_sign_in and attempts and all(
            (x := unexpected_answer(a.result)) and x[0] == 401 for a in attempts):
        return Check("session", False, "A request that should have been signed in got status 401. The test's sign-in may not have worked, which "
                     "says nothing about this function.", "doubt", transient=True, leaves=C.LOW)
    about_access = about_sign_in or spec.category in (T.AUTHORIZATION, T.SECURITY)
    if spec.user_role is None or about_access:
        return Check("session", None if about_access else True, "The scenario is about access itself." if about_access else "The scenario needs no sign-in.")
    on_purpose = any(isinstance(s.do, Navigate) and area(urlsplit(s.do.url).path)[0] == "auth.login" for s in spec.steps)

    def lost(r: ScenarioResult) -> str:
        url = next((s.url for s in r.steps if s.index == lead.step_index and s.url), "") or ""
        if not on_purpose and url and area(urlsplit(url).path)[0] == "auth.login":
            return "The test was on the sign-in page when the check failed."
        refused = sum(x.get("status") == 401 for x in r.requests)
        return "Most requests were refused with status 401." if refused >= 2 and refused * 2 >= len(r.requests) else ""

    why = [lost(a.result) for a in attempts]
    if why and all(why):
        return Check("session", False, f"{why[0]} The session may have been missing or expired.", "doubt", transient=True)
    return Check("session", True, "The session was still accepted.")


def leftovers(spec: ScenarioSpec, lead: AssertionResult, rivals: list[ScenarioSpec]) -> Check | None:
    """Only for checks that other scenarios of the run can disturb: counting, and that something is absent."""
    a = lead.assertion
    if a.kind not in _COUNTS:
        return None
    if a.kind == "element_count":
        got = _number(lead.actual)
        same = [r for r in rivals if r.feature_key and r.feature_key == spec.feature_key]
        if a.op in ("eq", "lt", "lte") and got is not None and a.number is not None and got > a.number and same:
            return Check("leftover_data", False, "More elements were counted than expected, and other scenarios of this run changed data in the "
                         "same area.", "doubt", transient=True)
        return Check("leftover_data", True, "No other scenario of this run explains the count.")
    before = spec.steps[:lead.step_index + 1]
    raw = next((x.value for s in reversed(before) for x in s.assertions if x.kind == a.kind and x.value), None)
    raw = str(raw or next((s.do.text for s in reversed(before) if isinstance(s.do, FindRecord)), ""))
    if not raw:
        return Check("leftover_data", None, "The text that identifies the record is not known.")
    if "{{unique}}" in raw or "{{vars." in raw:
        return Check("leftover_data", True, "The scenario looks for text that only it has written.")
    if any(isinstance(s.do, Fill) and s.do.value == raw for r in rivals for s in r.steps):
        return Check("leftover_data", False, "Another scenario of this run wrote the same text, so the check may have seen its data.", "doubt",
                     transient=True)
    return Check("leftover_data", True, "No other scenario of this run wrote this text.")


def consent(spec: ScenarioSpec, first: ScenarioResult, lead: AssertionResult) -> Check:
    seen = " ".join([lead.actual, *(s.error or "" for s in first.steps[:lead.step_index + 1])])
    if _CONSENT.search(seen) and not _CONSENT.search(spec.model_dump_json()):
        return Check("consent_dialog", False, "A cookie or consent dialog was in the way of the test.", "doubt")
    return Check("consent_dialog", True, "No consent dialog is mentioned in the result.")


def slow(attempts: list[Attempt], lead: AssertionResult) -> Check | None:
    if lead.assertion.kind not in _WAITS:
        return None

    def longest(r: ScenarioResult) -> float:
        return max((s.duration_ms for s in r.steps if s.index in (lead.step_index - 1, lead.step_index)), default=0)

    if all(longest(a.result) >= SLOW_MS for a in attempts):
        return Check("slow_page", False, f"The page took {longest(attempts[0].result) / 1000:.0f} seconds. The content may have come later.", "doubt",
                     transient=True)
    return Check("slow_page", True, "The page was not unusually slow.")


def everything_failed(requests: list[dict[str, Any]]) -> bool | None:
    """None: too few different addresses were asked to tell."""
    routes = {(x.get("method"), x.get("route")) for x in requests}
    if len(routes) < MIN_ROUTES:
        return None
    return sum(int(x.get("status") or 0) >= 500 for x in requests) >= OUTAGE_SHARE * len(requests)


def outage(attempts: list[Attempt], recovered: bool) -> Check:
    down = [everything_failed(a.around or a.result.requests) for a in attempts]
    if not any(down):
        return Check("server_available", None if None in down or not down else True,
                     "Too few requests were made at that time to tell." if None in down or not down else "The server answered other requests at that time.")
    if all(down) and recovered:
        return Check("server_available", False, "The server answered almost every request with an error at that moment, and the same address "
                     "worked at another time of this run.", "reject", F.ENVIRONMENT_FAILURE, transient=True)
    return Check("server_available", False, "The server answered almost every request with an error at that moment. This may be one outage and "
                 "not a defect of this function.", "doubt", transient=True)


# ---------------------------------------------------------------- does somebody say that this is right?
def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _COMMON


def intended(f: Finding, annotations: Iterable[Annotation]) -> Check:
    about = _words(f"{f.title} {f.expected} {f.actual} {f.description}")
    for a in annotations:
        if a.finding_id and a.finding_id == f.id:
            return Check("intended", False, f"A person marked this as intended: {a.text[:300]}", "reject", F.EXPECTED_BEHAVIOR)
    for a in annotations:
        said = _words(a.text)
        # A note about a whole feature does not excuse each of its findings. It has to speak of the same thing.
        if not a.finding_id and a.feature_id and a.feature_id == f.feature_id and len(said & about) >= max(2, len(said) / 2):
            return Check("intended", False, f"A person described this as intended for the feature: {a.text[:300]}", "doubt")
    return Check("intended", True, "Nobody marked this as intended.")


def _by_person(r: BusinessRule) -> bool:
    return r.status == "confirmed" or (r.provenance == "user_specified" and r.status != "rejected")


def role_at(spec: ScenarioSpec, index: int) -> str:
    """Who the scenario acts as at a step."""
    role, sessions, name = spec.user_role, {"main": spec.user_role}, "main"
    for s in spec.steps[:index + 1]:
        if isinstance(s.do, UseSession):
            shared = role if s.do.same_user_tab else s.do.role
            name = s.do.name
            role = sessions.setdefault(name, shared)
        elif isinstance(s.do, Login):
            role = sessions[name] = s.do.role
    sent = http_requests(spec.steps[index].do) if index < len(spec.steps) else []
    if sent and spec.adapter == "api":
        role = sent[0].auth_role
    return role or "guest"


def _request(spec: ScenarioSpec, index: int, pages: bool = False) -> HttpRequest | Navigate | None:
    """The last request up to a step. Of requests sent at one moment the first, unless they go to different operations:
    then nothing says which of them the check is about."""
    for s in reversed(spec.steps[:index + 1]):
        if pages and isinstance(s.do, Navigate):
            return s.do
        if sent := http_requests(s.do):
            return sent[0] if len({(x.method, urlsplit(x.url).path, x.auth_role) for x in sent}) == 1 else None
    return None


def allowed_by_rule(spec: ScenarioSpec, lead: AssertionResult, rules: Iterable[BusinessRule]) -> Check:
    """Looks for a rule that a person confirmed and that describes exactly the behaviour which was reported."""
    do = _request(spec, lead.step_index, pages=True)
    operation = (endpoint_key(do.method if isinstance(do, HttpRequest) else "GET", urlsplit(do.url).path) if do else "")
    fill = next((s.do for s in reversed(spec.steps[:lead.step_index + 1]) if isinstance(s.do, Fill)), None)
    for r in rules:
        if not _by_person(r):
            continue
        d = r.definition
        if r.kind == "permission" and spec.category == T.AUTHORIZATION and operation:
            method, _, path = str(d.get("operation", "")).partition(" ")
            if endpoint_key(method, path) == operation and role_at(spec, lead.step_index) in (d.get("roles") or []):
                return Check("business_rule", False, f"A confirmed rule allows this: {r.statement[:300]}", "reject", F.EXPECTED_BEHAVIOR)
        if r.kind == "limit" and d.get("of", "value") == "value" and lead.assertion.kind == "field_invalid" and fill and not d.get("max_expression"):
            t, value = lead.assertion.target, _number(fill.value)
            names = {re.sub(r"\W|_", "", str(n)).lower() for n in (t.name, t.label) if n} if t else set()
            same = re.sub(r"\W|_", "", str(d.get("field", ""))).lower() in names and names & {
                re.sub(r"\W|_", "", str(n)).lower() for n in (fill.target.name, fill.target.label) if n}
            low, high = d.get("minimum"), d.get("maximum")
            if same and value is not None and (low, high) != (None, None):
                inside = operator.lt if d.get("exclusive") else operator.le
                if (low is None or inside(low, value)) and (high is None or inside(value, high)):
                    return Check("business_rule", False, f"A confirmed rule accepts the value {fill.value}: {r.statement[:300]}", "reject", F.EXPECTED_BEHAVIOR)
    return Check("business_rule", True, "No confirmed rule says that this is right.")


def origin(spec: ScenarioSpec, lead: AssertionResult, rules: dict[str, BusinessRule], author: str) -> Check:
    """Where the expectation comes from. Only a binding origin supports a confirmed defect."""
    oracle = lead.assertion.oracle
    if oracle == "universal":
        return Check("expectation", True, "This is always wrong, whatever the application is for.")
    known = [rules[k] for k in spec.rule_keys if k in rules]
    if known and all(r.status == "rejected" for r in known):
        return Check("expectation", False, "A person rejected the rule behind this expectation.", "reject", F.EXPECTED_BEHAVIOR)
    if oracle == "heuristic":
        return Check("expectation", False, "The expectation is a convention and not a requirement. The finding can only be a possible defect.", "")
    if author == "llm":
        return Check("expectation", False, "A model wrote this expectation, so it is not a requirement.", "doubt")
    if spec.rule_keys:
        if not known:
            return Check("expectation", None, "The rule behind this expectation no longer exists.")
        if any(r.conflicts for r in known):
            return Check("expectation", False, "The rule behind this expectation contradicts another rule.", "doubt")
        if all(r.status == "outdated" for r in known):
            return Check("expectation", False, "The rule behind this expectation is outdated.", "doubt")
        if not any(_by_person(r) or r.provenance in BINDING for r in known):
            return Check("expectation", False, "The rule behind this expectation is an assumption that nobody confirmed.", "doubt")
    return Check("expectation", True, "The expectation comes from a requirement, the source or the documentation.")


def documented(spec: ScenarioSpec, lead: AssertionResult, openapi: dict[str, Any] | None) -> Check | None:
    """A refusal that the documentation names for this operation is no surprise. A documented success proves nothing,
    because it does not say for which input."""
    got = _number(lead.actual)
    if lead.assertion.kind != "http_status" or lead.assertion.oracle != "heuristic" or got is None or not 400 <= got < 500 or not openapi:
        return None
    do = _request(spec, lead.step_index)
    paths = openapi.get("paths")
    hit = match(urlsplit(do.url).path, paths) if do and isinstance(paths, dict) else None
    operation = paths[hit[0]].get(do.method.lower()) if hit and isinstance(paths[hit[0]], dict) else None
    if isinstance(operation, dict) and str(int(got)) in (operation.get("responses") or {}):
        return Check("documentation", False, f"The API documentation names status {int(got)} for this operation.", "doubt")
    return Check("documentation", True, "The documentation does not name this answer.")


# ---------------------------------------------------------------- the decision
def lower(f: Finding, classification: str, confidence: str) -> None:
    """The only place that changes the finding. It cannot raise anything."""
    if _RANK.get(classification, 3) < _RANK.get(f.classification, 3):
        f.classification = classification
    if _CONFIDENCE.index(confidence) < _CONFIDENCE.index(f.confidence):
        f.confidence = confidence


def decide(f: Finding, checks: list[Check], run_id: str | None) -> dict[str, Any]:
    old = f.verification or {}
    failed = [c for c in checks if c.passed is False and c.effect]
    if old.get("verdict") == UPHELD and old.get("run_id") not in (None, run_id) and failed and all(c.transient for c in failed):
        checks.append(Check("earlier_run", True, "An earlier run showed this under normal conditions, so the conditions of this run change nothing."))
        failed = []
    rejects = [c for c in failed if c.effect == "reject"]
    if rejects and f.status == "triaged" and not any(c.name == "intended" for c in rejects):
        checks.append(Check("triage", True, "A person accepted this finding, so it is not rejected here."))
        verdict, rejects = DOUBTFUL, []
    elif rejects:
        verdict = REJECTED
    else:
        verdict = DOUBTFUL if failed else UPHELD
    same_run = old.get("run_id") == run_id and old.get("before")
    before = old["before"] if same_run and _RANK.get(old["before"]["classification"], 3) >= _RANK.get(f.classification, 3) else {
        "classification": str(f.classification), "confidence": str(f.confidence)}
    if verdict == REJECTED:
        lower(f, next((c.becomes for c in rejects if c.becomes != F.UNVERIFIED), F.UNVERIFIED), C.LOW)
    elif verdict == DOUBTFUL and f.status != "triaged":
        lower(f, F.POTENTIAL_BUG if f.classification in _NEEDS_PROOF else f.classification,
              min((c.leaves for c in failed), key=_CONFIDENCE.index, default=C.MEDIUM))
    return {"verdict": verdict, "checks": [{"name": c.name, "passed": c.passed, "detail": c.detail} for c in checks],
            "reason": " ".join(c.detail for c in (rejects or failed)), "run_id": run_id, "before": before,
            "group": next((c.group for c in failed if c.group), "")}


# ---------------------------------------------------------------- facts from the database
def _purposes(key: str) -> tuple[str, str]:
    parts = key.removeprefix("flaky:").split(":", 2)
    return (f"compat:{parts[1]}", f"recheck:{parts[1]}") if parts[0] == "compat" and len(parts) > 2 else ("test", "reproduce")


def _overlaps(e: ScenarioExecution, start: datetime, end: datetime) -> bool:
    return bool(e.started_at and e.finished_at and e.started_at <= end and e.finished_at >= start)


def _attempt(facts: RunFacts, e: ScenarioExecution, r: ScenarioResult) -> Attempt:
    if not (e.started_at and e.finished_at):
        return Attempt(r)
    return Attempt(r, [x for other, seen in facts.results() if _overlaps(other, e.started_at, e.finished_at) for x in seen.requests])


def _recovered(facts: RunFacts, attempts: list[Attempt]) -> bool:
    broken = {(x.get("method"), x.get("route")) for a in attempts for x in classify.server_errors(a.result)}
    fine = {(x.get("method"), x.get("route")) for _, r in facts.results() for x in r.requests if 0 < int(x.get("status") or 0) < 500}
    return bool(broken) and broken <= fine


def _scenario_checks(facts: RunFacts, f: Finding) -> list[Check] | None:
    """None when no failed execution of this run belongs to the finding."""
    first_purpose, again_purpose = _purposes(f.key)
    mine = [(e, r) for e, r in facts.results() if e.scenario_id == f.scenario_id]
    e, result = next(((e, r) for e, r in mine if e.purpose == first_purpose and classify.is_application_failure(e.status, e.failure_classification, r)),
                     (None, None))
    if e is None:
        return None
    from .service import _same_failure

    spec = facts.spec(e.scenario_version_id)
    lead = classify.lead_assertion(classify.failed_assertions(result))
    repeats = [(x, r) for x, r in mine if x.purpose == again_purpose and x.scenario_version_id == e.scenario_version_id]
    again = [(x, r) for x, r in repeats if x.status == R.FAILED and _same_failure(result, r)]
    if f.classification == F.FLAKY_TEST:
        return [Check("reproduction", True, "It failed once and passed when it was repeated. That is what this finding says.")]
    attempts = [_attempt(facts, x, r) for x, r in [(e, result), *again]]
    rivals = []
    if lead.assertion.kind in _COUNTS:
        others = {x.scenario_version_id for x, _ in facts.results() if x.scenario_id != f.scenario_id}
        rivals = [s for v in sorted(others) if (s := facts.spec(v)).mutates_state]
    bundle = facts.discovery() if lead.assertion.kind == "http_status" and lead.assertion.oracle == "heuristic" else None
    author = facts.db.scalar(select(Scenario.origin).where(Scenario.id == f.scenario_id)) or ""
    found = [
        common_cause(result, facts.common()), compared(lead), repeated(lead, [r for _, r in again], len(repeats)), own_steps(spec, result, lead), own_fault(spec, result, lead),
        session(spec, attempts, lead), leftovers(spec, lead, rivals), consent(spec, result, lead), slow(attempts, lead),
        outage(attempts, _recovered(facts, attempts)), origin(spec, lead, {r.key: r for r in facts.rules}, author),
        allowed_by_rule(spec, lead, facts.rules), documented(spec, lead, bundle.openapi if bundle else None)]
    return [c for c in found if c]


def _observation_checks(facts: RunFacts, f: Finding) -> list[Check]:
    if not f.key.startswith("server_error:"):
        return []
    bundle = facts.discovery()
    down = everything_failed([q.model_dump() for q in bundle.requests]) if bundle else None
    if down:
        return [Check("server_available", False, "The server answered almost every request of the exploration with an error. This may be one outage "
                      "and not a defect of this function.", "doubt", transient=True)]
    return [Check("server_available", down if down is None else True,
                  "Too few requests were made to tell." if down is None else "The server answered other requests.")]


def verify(db: Session, finding: Finding, facts: RunFacts | None = None) -> None:
    """Fills finding.verification. Safe to repeat. `facts` saves reading the run again for each of its findings."""
    run = facts.run if facts else db.get(TestRun, finding.last_run_id) if finding.last_run_id else None
    if run is None:
        return
    facts = facts or RunFacts.load(db, run)
    files = list(db.execute(select(EvidenceAsset.run_id, EvidenceAsset.project_id).join(
        FindingEvidence, FindingEvidence.evidence_id == EvidenceAsset.id).where(FindingEvidence.finding_id == finding.id)))
    files = [r for r, project in files if project == finding.project_id]
    own = _scenario_checks(facts, finding) if finding.scenario_id else None
    first = Attempt(ScenarioResult(status=R.FAILED)) if own is not None else None
    checks = [recorded(first, len(files), files.count(run.id), finding), *(own if own is not None else _observation_checks(facts, finding)),
              intended(finding, facts.annotations)]
    old = finding.verification or {}
    result = decide(finding, checks, run.id)
    if "opinion" in old and old.get("checks") == result["checks"]:
        result["opinion"] = old["opinion"]
    if "reviews" in old:  # each names the run that it is about
        result["reviews"] = old["reviews"]
    finding.verification = result
    db.flush()


def ask_for_opinion(db: Session, f: Finding, *, run_id: str | None) -> bool:
    """For a doubtful finding with a high impact, what a model thinks. It is stored beside the checks and changes nothing."""
    from ...agents import runner
    from ...agents.contracts import SECOND_LOOK

    v = f.verification or {}
    if v.get("verdict") != DOUBTFUL or f.severity not in (S.CRITICAL, S.HIGH) or v.get("opinion") or not runner.available():
        return False
    out = runner.run_agent(db, SECOND_LOOK, {
        "finding": {"title": f.title[:300], "expected": f.expected[:2000], "actual": f.actual[:4000], "description": f.description[:2000],
                    "steps": [str(x)[:300] for x in f.reproduction[:40]]},
        "checks": json.loads(json.dumps(v["checks"]))}, organization_id=f.organization_id, project_id=f.project_id, run_id=run_id)
    if out is None:
        return False
    f.verification = {**v, "opinion": {"leaning": out.leaning, "text": out.reason, "confidence": out.confidence,
                                       "evidence_level": SECOND_LOOK.evidence_level}}
    return True
