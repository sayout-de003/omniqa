import re
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import (
    Confidence,
    EvidenceLevel,
    ExecutionResultStatus,
    FindingClassification,
    Severity,
    VerificationStatus,
)
from omniqa_contracts.protocol import ScenarioResult
from omniqa_contracts.scenario import Click, Navigate, ScenarioSpec
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import NotFound
from ...db.models import (
    BusinessRule,
    EvidenceAsset,
    Feature,
    Finding,
    FindingEvidence,
    GraphEdge,
    GraphNode,
    Scenario,
    ScenarioExecution,
    ScenarioVersion,
    TestRun,
)
from . import classify, counting
from .correlate import Correlation, SourceIndex, correlate, element_of, reported
from .verify import RunFacts, ask_for_opinion, verify

R = ExecutionResultStatus
CLOSED = ("fixed", "verified_fixed")
# A later, weaker sighting must not lower what an earlier run established.
_STRENGTH = {FindingClassification.UNVERIFIED: 0, FindingClassification.FLAKY_TEST: 1, FindingClassification.POTENTIAL_BUG: 2,
             FindingClassification.EXPECTED_BEHAVIOR: 0, FindingClassification.IMPROVEMENT: 0, FindingClassification.UX_CONCERN: 2}


def _run(db: Session, run_id: str) -> TestRun:
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    return run


def _attach(db: Session, finding: Finding, evidence_ids: Iterable[str]) -> None:
    wanted = set(evidence_ids)
    if not wanted:
        return
    real = set(db.scalars(select(EvidenceAsset.id).where(EvidenceAsset.id.in_(wanted), EvidenceAsset.project_id == finding.project_id)))
    real -= set(db.scalars(select(FindingEvidence.evidence_id).where(FindingEvidence.finding_id == finding.id)))
    db.add_all(FindingEvidence(organization_id=finding.organization_id, finding_id=finding.id, evidence_id=e) for e in sorted(real))


def source_index(db: Session, project_id: str) -> SourceIndex | None:
    from ..knowledge_graph.service import latest_bundle

    found = latest_bundle(db, project_id)
    return SourceIndex(found[1]) if found else None


def _upsert(db: Session, run: TestRun, key: str, verdict: classify.Verdict, **values: Any) -> tuple[Finding, bool]:
    """One finding per project and key. Returns whether it is new or was reopened."""
    key = key[:400]
    f = db.scalar(select(Finding).where(Finding.project_id == run.project_id, Finding.key == key))
    values["title"] = values["title"][:300]
    judged = {"classification": verdict.classification, "severity": verdict.severity, "confidence": verdict.confidence,
              "evidence_level": verdict.evidence_level}
    fresh = f is None
    if f is None:
        f = Finding(organization_id=run.organization_id, project_id=run.project_id, key=key, first_run_id=run.id, **judged, **values)
        db.add(f)
    else:
        reopened = f.status in CLOSED and verdict.classification not in (FindingClassification.FLAKY_TEST, FindingClassification.UNVERIFIED)
        if reopened:
            fresh, f.status = True, "open"
            f.verification = {}  # what an earlier run showed was fixed since
            if verdict.classification == FindingClassification.CONFIRMED_BUG:
                judged["classification"] = FindingClassification.REGRESSION
        weaker = _STRENGTH.get(verdict.classification, 3) < _STRENGTH.get(f.classification, 3)
        if reopened or not weaker:
            # The same cause as before keeps its explanation, so that the model is not asked again on every run.
            old, new = f.root_cause, values.get("root_cause") or {}
            if "hypothesis" in old and new.get("text") == old.get("text"):
                values["root_cause"] = {**new, "hypothesis": old["hypothesis"]}
            person_set = f.status == "triaged"  # triage may have changed the severity
            for k, v in {**judged, **values}.items():
                if not (person_set and k in ("severity", "title")):
                    setattr(f, k, v)
    f.last_run_id, f.environment_id = run.id, run.environment_id
    f.application_version, f.commit_sha = run.application_version or f.application_version, run.commit_sha or f.commit_sha
    db.flush()
    _graph(db, f)
    return f, fresh


def _impact(db: Session, project_id: str, verdict: classify.Verdict, *, feature_id: str | None, category: str | None = None,
            rule_keys: Iterable[str] = ()) -> str:
    keys = list(rule_keys)
    feature = db.get(Feature, feature_id) if feature_id else None
    rules = db.execute(select(BusinessRule.statement, BusinessRule.provenance, BusinessRule.status).where(
        BusinessRule.project_id == project_id, BusinessRule.key.in_(keys), BusinessRule.status != "rejected").order_by(BusinessRule.key)).all() if keys else []
    return classify.impact(severity=verdict.severity, classification=verdict.classification, category=category, rules=[tuple(x) for x in rules],
                           feature=feature.name if feature else "", feature_risk=feature.risk if feature else "")


def second_look(db: Session, f: Finding, facts: RunFacts) -> None:
    f.root_cause = classify.causes(f.root_cause, expected=f.expected, actual=f.actual, title=f.title, reproduced=f.reproduced_count > 1)
    verify(db, f, facts)


def _graph(db: Session, f: Finding) -> None:
    feature = db.get(Feature, f.feature_id) if f.feature_id else None
    parent = db.scalar(select(GraphNode).where(GraphNode.project_id == f.project_id, GraphNode.kind == "feature", GraphNode.key == feature.key)) if feature else None
    node = db.scalar(select(GraphNode).where(GraphNode.project_id == f.project_id, GraphNode.kind == "finding", GraphNode.key == f.id))
    common = {"organization_id": f.organization_id, "project_id": f.project_id, "origin": "ui", "confidence": f.confidence,
              "status": VerificationStatus.OBSERVED, "commit_sha": f.commit_sha, "application_version": f.application_version,
              "last_observed_at": datetime.now(UTC)}
    if node is None:
        node = GraphNode(kind="finding", key=f.id, label=f.title, data={"severity": f.severity}, **common)
        db.add(node)
        db.flush()
        if parent:
            db.add(GraphEdge(from_id=node.id, to_id=parent.id, kind="affects", **common))
    else:
        node.label, node.data, node.last_observed_at = f.title, {"severity": f.severity}, common["last_observed_at"]


def _alert(db: Session, f: Finding) -> None:
    from ..notifications.service import notify

    # Both can apply: a target may listen to only one of them.
    events = []
    if f.severity == Severity.CRITICAL and f.confidence == Confidence.HIGH:
        events.append(("finding.critical", "Critical defect"))
    if f.classification == FindingClassification.SECURITY_VULNERABILITY:
        events.append(("finding.security", "Security finding"))
    for event, label in events:
        notify(db, organization_id=f.organization_id, event=event, title=f"{label}: {f.title}", body=f.actual or f.description,
               url=f"/projects/{f.project_id}/findings/{f.id}", data={"finding_id": f.id, "classification": f.classification})


def _feature_for(db: Session, project_id: str, url: str) -> str | None:
    from ..knowledge_graph.paths import area

    f = db.scalar(select(Feature).where(Feature.project_id == project_id, Feature.key == area(url)[0])) if url else None
    return (f.merged_into_id or f.id) if f else None


# ---------------------------------------------------------------- observations
def observation_key(o: Observation) -> str:
    if o.kind == "server_error" and (o.data.get("route") or o.data.get("url")):
        return classify.server_error_key(o.data.get("method"), o.data.get("route") or o.data["url"])
    if o.kind == "js_exception" and o.data.get("message"):
        return f"js:{classify.fingerprint(str(o.data['message']).splitlines()[0])}"
    return f"obs:{o.key}"


def _element_of(o: Observation) -> dict[str, str]:
    """The element that an observation is about. Low contrast comes from a style, so its element is not the place."""
    if o.kind == "axe_violation" and "contrast" not in str(o.data.get("rule") or ""):
        tag = re.search(r"for example (<[^>]*>[^<.]*)", o.detail)
        return element_of(html=tag[1]) if tag else {}
    return element_of(o.target) if o.kind == "dead_control" else {}


def process_observations(db: Session, run_id: str, observations: list[Observation]) -> list[str]:
    run = _run(db, run_id)
    index = source_index(db, run.project_id) if observations else None
    ids: dict[str, bool] = {}
    for o in observations:
        failed = [{"method": o.data.get("method"), "route": o.data.get("route"), "url": o.data.get("url"), "status": o.data.get("status"),
                   "body": o.data.get("body") or o.data.get("body_excerpt")}] if o.kind == "server_error" else []
        c = correlate(index, failed_requests=failed, console_errors=[o.detail, str(o.data.get("stack") or "")] if o.kind == "js_exception" else [],
                      element=_element_of(o), page_route=(urlsplit(o.page_url).path or None) if _element_of(o) else None)
        claimed, feature_id = str(o.data.get("classification") or ""), _feature_for(db, run.project_id, o.page_url)
        verdict = classify.judge_observation(o.kind, o.severity, o.evidence_level, o.data.get("confidence"), claimed)
        f, fresh = _upsert(
            db, run, observation_key(o), verdict,
            dimension=classify.dimension(kind=o.kind, classification=verdict.classification, claimed=str(o.data.get("dimension") or "")),
            impact=_impact(db, run.project_id, verdict, feature_id=feature_id),
            title=o.title, description=o.detail, page_url=o.page_url, expected=str(o.data.get("expected") or ""),
            actual=str(o.data.get("actual") or o.detail), reproduction=o.reproduction, feature_id=feature_id,
            source_refs=[x.dump() for x in c.locations] + reported(o.data), root_cause=c.root_cause(),
            **({"remediation": str(o.data["fix"])[:2000]} if o.data.get("fix") else {}))
        _attach(db, f, o.evidence_ids)
        ids[f.id] = ids.get(f.id, False) or fresh
    facts = RunFacts.load(db, run) if ids else None
    for fid in ids:
        second_look(db, db.get(Finding, fid), facts)
    if ids:
        counting.link_causes(db, run)
    for fid, fresh in ids.items():
        if fresh and counting.counts(f := db.get(Finding, fid)):
            _alert(db, f)
    db.flush()
    return list(ids)


# ---------------------------------------------------------------- scenario failures
def _failures(db: Session, run_id: str) -> list[ScenarioExecution]:
    rows = db.scalars(select(ScenarioExecution).where(
        ScenarioExecution.run_id == run_id, ScenarioExecution.purpose == "test", ScenarioExecution.status == R.FAILED).order_by(ScenarioExecution.id))
    return [e for e in rows if e.result and classify.is_application_failure(e.status, e.failure_classification, ScenarioResult.model_validate(e.result))]


def failures_to_reproduce(db: Session, run_id: str) -> list[str]:
    return [e.id for e in _failures(db, run_id)]


def _same_failure(first: ScenarioResult, again: ScenarioResult) -> bool:
    def signature(r: ScenarioResult) -> set[tuple[int, str]]:
        return {(a.step_index, a.assertion.kind) for a in classify.failed_assertions(r)}

    return bool(signature(first) & signature(again))


def _passed_before(db: Session, e: ScenarioExecution, run: TestRun) -> bool:
    """The last earlier result of this scenario in the same environment was a pass."""
    last = db.scalar(select(ScenarioExecution.status).join(TestRun, TestRun.id == ScenarioExecution.run_id).where(
        ScenarioExecution.scenario_id == e.scenario_id, ScenarioExecution.purpose == "test", TestRun.id < run.id,
        TestRun.environment_id == run.environment_id, ScenarioExecution.status.in_([R.PASSED, R.FAILED]),
    ).order_by(ScenarioExecution.id.desc()).limit(1))
    return last == R.PASSED


def investigate(db: Session, run_id: str) -> list[str]:
    """Runs after reproduction. Safe to repeat."""
    run = _run(db, run_id)
    failures = _failures(db, run_id)
    index = source_index(db, run.project_id) if failures else None
    findings: dict[str, bool] = {}
    for e in failures:
        first = ScenarioResult.model_validate(e.result)
        scenario = db.get(Scenario, e.scenario_id)
        spec = ScenarioSpec.model_validate(db.get(ScenarioVersion, e.scenario_version_id).spec)
        repeats = list(db.scalars(select(ScenarioExecution).where(
            ScenarioExecution.run_id == run_id, ScenarioExecution.purpose == "reproduce", ScenarioExecution.scenario_version_id == e.scenario_version_id)))
        # Only runs that reached a verdict count. A blocked repeat is no evidence either way.
        judged = [x for x in repeats if x.status in (R.PASSED, R.FAILED) and x.result]
        again = [x for x in judged if x.status == R.FAILED and _same_failure(first, ScenarioResult.model_validate(x.result))]
        failed = classify.failed_assertions(first)
        verdict = classify.judge(scenario.category, failed, reproduced=len(again), attempted=len(judged), passed_before=_passed_before(db, e, run))
        flaky = verdict.classification == FindingClassification.FLAKY_TEST
        e.flaky = flaky
        lead = classify.lead_assertion(failed)
        c = _correlate_scenario(index, first, spec)
        key = f"flaky:{scenario.key}" if flaky else classify.scenario_finding_key(scenario.key, first)
        page = next((s.url for s in first.steps if s.index == lead.step_index and s.url), "") or next((s.url for s in reversed(first.steps) if s.url), "") or ""
        known = db.scalar(select(Finding).where(Finding.project_id == run.project_id, Finding.key == key[:400]))
        shared = known is not None and known.id in findings  # another scenario of this run hit the same defect
        if shared and classify.SEVERITIES.index(known.severity) >= classify.SEVERITIES.index(verdict.severity):
            f = known
            f.reproduced_count, f.attempted_count = f.reproduced_count + 1 + len(again), f.attempted_count + 1 + len(judged)
        else:
            f, fresh = _upsert(
                db, run, key, verdict, title=_title(scenario.title, lead, first, flaky), description=first.summary or spec.objective,
                page_url=page, expected=lead.expected or lead.assertion.description, actual=lead.actual, reproduction=_steps(spec),
                feature_id=scenario.feature_id, scenario_id=scenario.id, reproduced_count=1 + len(again), attempted_count=1 + len(judged),
                source_refs=[x.dump() for x in c.locations], root_cause=c.root_cause(),
                dimension=classify.dimension(category=scenario.category, rule_keys=spec.rule_keys, classification=verdict.classification),
                impact=_impact(db, run.project_id, verdict, feature_id=scenario.feature_id, category=scenario.category, rule_keys=spec.rule_keys))
            findings[f.id] = findings.get(f.id, False) or fresh
        _attach(db, f, db.scalars(select(EvidenceAsset.id).where(EvidenceAsset.scenario_execution_id.in_([e.id, *(x.id for x in repeats)]))))
    own = set(findings)
    if run.config.get("compatibility"):
        from . import compatibility

        for fid, fresh in compatibility.investigate(db, run, index or source_index(db, run.project_id)).items():
            findings.setdefault(fid, fresh)
    facts = RunFacts.load(db, run)
    for fid in findings:
        second_look(db, db.get(Finding, fid), facts)
    counting.link_causes(db, run)
    for fid, fresh in findings.items():
        f = db.get(Finding, fid)
        if fresh and counting.counts(f):
            _alert(db, f)
        # One explanation per cause is enough, and none for what does not count.
        if fid in own and run.config.get("use_llm", True) and f.classification != FindingClassification.FLAKY_TEST and counting.counts(f):
            ask_for_opinion(db, f, run_id=run.id)
            hypothesize(db, f, run_id=run.id, index=index)
    _record_passes(db, run)
    db.flush()
    return list(findings)


def _element_of_step(spec: ScenarioSpec, lead: Any) -> dict[str, str]:
    """A control that does nothing. Any other failed check may just as well come from the code behind the page."""
    do = spec.steps[lead.step_index].do if lead.step_index < len(spec.steps) else None
    return element_of(do.target) if lead.assertion.kind == "state_changed" and isinstance(do, Click) else {}


def _correlate_scenario(index: SourceIndex | None, r: ScenarioResult, spec: ScenarioSpec) -> Correlation:
    lead = classify.lead_assertion(classify.failed_assertions(r))
    page = next((s.url for s in r.steps if s.index == lead.step_index and s.url), None)
    if spec.category in ("authorization", "session"):  # the page that was asked for, wherever the browser ended up
        page = next((s.do.url for s in reversed(spec.steps[:lead.step_index + 1]) if isinstance(s.do, Navigate)), page)
    errors = classify.server_errors(r)
    return correlate(index, failed_requests=errors, console_errors=r.console_errors if lead.assertion.kind == "no_console_error" or errors else [],
                     requests=r.requests, access_failure=spec.category in ("authorization", "session"), element=_element_of_step(spec, lead),
                     page_route=urlsplit(page).path if page else None)


def recorrelate(db: Session, f: Finding, index: SourceIndex) -> Correlation:
    """Uses the newest failed execution of the finding's scenario, else the address the finding names."""
    e = db.scalar(select(ScenarioExecution).where(ScenarioExecution.scenario_id == f.scenario_id, ScenarioExecution.status == R.FAILED)
                  .order_by(ScenarioExecution.id.desc()).limit(1)) if f.scenario_id else None
    if e and e.result:
        r = ScenarioResult.model_validate(e.result)
        if classify.failed_assertions(r):
            return _correlate_scenario(index, r, ScenarioSpec.model_validate(db.get(ScenarioVersion, e.scenario_version_id).spec))
    if f.key.startswith("server_error:"):
        method, route = f.key.removeprefix("server_error:").split(" ", 1)
        return correlate(index, failed_requests=[{"method": method, "route": route, "status": "a 5xx status", "body": f.actual}])
    return correlate(index, console_errors=[f.actual, f.description], page_route=urlsplit(f.page_url).path or None)


def _title(scenario: str, lead, r: ScenarioResult, flaky: bool) -> str:
    if flaky:
        return f"Unstable test: {scenario}"
    errors = classify.server_errors(r)
    if errors and lead.assertion.kind in ("no_server_error", "http_status", "state_changed"):
        return f"{errors[0].get('method')} {errors[0].get('route') or errors[0].get('url')} returns {errors[0].get('status')}"
    if lead.assertion.kind == "no_console_error" and r.console_errors:
        return f"JavaScript error: {r.console_errors[0].splitlines()[0]}"
    return f"Failed: {scenario}"


def _steps(spec: ScenarioSpec) -> list[str]:
    return [*spec.preconditions, *(s.title for s in spec.steps)]


def _record_passes(db: Session, run: TestRun) -> None:
    from ..features.service import mark_verified

    passed = db.execute(select(ScenarioExecution.scenario_id, Scenario.feature_id).join(Scenario, Scenario.id == ScenarioExecution.scenario_id).where(
        ScenarioExecution.run_id == run.id, ScenarioExecution.purpose.in_(["test", "verify_fix"]), ScenarioExecution.status == R.PASSED)).all()
    mark_verified(db, {fid for _, fid in passed if fid})
    if not passed:
        return
    for f in db.scalars(select(Finding).where(Finding.project_id == run.project_id, Finding.environment_id == run.environment_id,
                                              Finding.scenario_id.in_([s for s, _ in passed]), Finding.status.in_(["open", "triaged", "fixed"]),
                                              Finding.key.not_like("compat:%"))):  # a pass here says nothing about another browser
        close_if_fixed(db, run, f)


def close_if_fixed(db: Session, run: TestRun, f: Finding) -> None:
    """A pass alone can be luck. It proves a fix when someone reported one or when a different build was tested."""
    other_build = any(new and old and new != old for new, old in ((run.commit_sha, f.commit_sha), (run.application_version, f.application_version)))
    if f.last_run_id != run.id and f.classification != FindingClassification.FLAKY_TEST and (f.status == "fixed" or other_build or run.kind == "verify"):
        f.status, f.last_run_id = "verified_fixed", run.id
        counting.release(db, f)


# ---------------------------------------------------------------- optional model hypothesis
def hypothesize(db: Session, f: Finding, *, run_id: str | None = None, index: SourceIndex | None = None) -> bool:
    """Adds a model explanation beside the evidence. It never changes classification, severity or confidence."""
    from ...agents import runner
    from ...agents.contracts import ROOT_CAUSE

    if not runner.available() or f.root_cause.get("hypothesis"):
        return False
    index = index or source_index(db, f.project_id)
    excerpts = []
    for n, r in enumerate(f.source_refs[:8]):
        s = index.symbol_at(r["path"], r["line_start"]) if index else None
        text = r.get("excerpt") or (s.ref.excerpt if s else None)
        if text:
            excerpts.append({"id": f"s{n}", "path": r["path"], "line": r["line_start"], "text": text[:6000]})
    if not excerpts:
        return False
    out = runner.run_agent(
        db, ROOT_CAUSE, {"finding": {"title": f.title, "classification": f.classification, "steps": f.reproduction},
                         "failure": {"expected": f.expected, "actual": f.actual[:4000], "evidence": f.root_cause}, "excerpts": excerpts},
        organization_id=f.organization_id, project_id=f.project_id, run_id=run_id)
    if out is None:
        return False
    known = {x["id"]: x for x in excerpts}
    f.root_cause = {**f.root_cause, "hypothesis": {
        "text": out.explanation, "evidence_level": EvidenceLevel.AI_INTERPRETATION, "confidence": out.confidence,
        "suspects": [{"path": known[s.ref]["path"], "line": known[s.ref]["line"], "reason": s.reason} for s in out.suspects if s.ref in known]}}
    if not f.remediation:
        f.remediation = out.remediation
    return True
