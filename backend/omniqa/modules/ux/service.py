"""The UX review of a run: rules on the captures, walkthroughs of the main workflows, and what could not be judged."""

from collections import defaultdict
from collections.abc import Callable
from typing import Any

import structlog
from omniqa_contracts.discovery import DiscoveryBundle, Observation
from omniqa_contracts.enums import (
    Confidence,
    EvidenceLevel,
    EvidenceType,
    FindingClassification,
    Operation,
)
from omniqa_contracts.quality import Dimension, UxCapture
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import NotFound
from ...db.models import EvidenceAsset, Finding, TestJob, TestRun, Walkthrough
from . import ai, heuristics, walkthrough
from .heuristics import MAX_FINDINGS, Issue
from .screens import Screen, say

log = structlog.get_logger()
MAX_SCREENS_LISTED, MAX_ELEMENTS_LISTED, MAX_EVIDENCE = 50, 20, 10
_BROKEN = {"unlabeled_control": Dimension.ACCESSIBILITY, "technical_text": Dimension.UX}
# Rules that rest on an action. Without the action, silence proves nothing.
_ACTION = {"refused_silently": "empty_submit", "error_vague": "empty_submit", "error_not_in_words": "empty_submit",
           "error_out_of_view": "empty_submit", "looks_clickable": "click", "destructive_unconfirmed": "destructive"}
# axe measures the same with more exceptions than a capture can.
_AXE = {"unlabeled_control": {"button-name", "link-name", "input-button-name", "label", "select-name", "aria-command-name", "aria-input-field-name"},
        "small_targets": {"target-size"}, "unclear_location": {"document-title"}}
_OPEN = ("open", "triaged", "fixed")
MODEL_REASON = {
    "off": "This run was started without a model.", "no_model": "No model is configured.",
    "no_vision": "The configured model does not read pictures, or that is not known.",
    "failed": "The model gave no usable answer, or the budget is used up.", "no_pictures": "There was no picture that could be shown to the model.",
}


def load_screens(db: Session, run: TestRun) -> tuple[list[Screen], int]:
    """The newest capture of each page, role and size, and how many could not be read."""
    from ..evidence.service import read_bytes

    found: dict[tuple[str, str, tuple[int, int]], Screen] = {}
    unreadable = 0
    for id_ in db.scalars(select(EvidenceAsset.id).where(EvidenceAsset.run_id == run.id, EvidenceAsset.project_id == run.project_id,
                                                        EvidenceAsset.type == EvidenceType.UX_CAPTURE).order_by(EvidenceAsset.id)):
        try:
            c = UxCapture.model_validate_json(read_bytes(db, id_))
        except ValidationError:
            unreadable += 1
            continue
        found[c.route, c.role, c.viewport] = Screen(c, id_)
    # Ordered, so that the same captures always give the same texts.
    return [found[k] for k in sorted(found)], unreadable


def _discovery(db: Session, run: TestRun) -> DiscoveryBundle | None:
    from ..evidence.service import read_bytes

    A = EvidenceAsset
    id_ = db.scalar(select(A.id).where(A.project_id == run.project_id, A.environment_id == run.environment_id, A.type == EvidenceType.DISCOVERY_BUNDLE)
                    .order_by((A.run_id == run.id).desc().nulls_last(), A.id.desc()).limit(1))
    return DiscoveryBundle.model_validate_json(read_bytes(db, id_)) if id_ else None


def _already_reported(db: Session, run: TestRun) -> Callable[[str, str], bool]:
    seen: dict[str, set[str]] = defaultdict(set)
    for key in db.scalars(select(Finding.key).where(Finding.project_id == run.project_id, Finding.last_run_id == run.id,
                                                    Finding.key.startswith("obs:axe_violation:"))):
        route, _, rule = key.removeprefix("obs:axe_violation:").removesuffix(":dark").rpartition(":")
        seen[route].add(rule)
    return lambda rule, route: bool(_AXE.get(rule, set()) & seen[route])


def _places(issue: Issue) -> list[dict[str, Any]]:
    seen = sorted({(h.screen.route, h.screen.role, h.screen.view) for h in issue.hits})
    return [{"route": r, "role": role, "viewport": v} for r, role, v in seen]


def _elements(issue: Issue) -> list[dict[str, Any]]:
    out = []
    for h in issue.hits:
        for ref in h.refs:
            if (e := h.screen.by_ref.get(ref)) is not None:
                out.append({"route": h.screen.route, "viewport": h.screen.view, "ref": ref, "name": say(e), "box": list(e.box),
                            "screenshot_evidence_id": h.screenshot_id or h.screen.capture.screenshot_evidence_id})
    return out[:MAX_ELEMENTS_LISTED]


def observation(issue: Issue) -> Observation:
    r, first = issue.rule, issue.hits[0]
    routes = list(dict.fromkeys(h.screen.route for h in issue.hits))
    kind = {"broken": r.key, "concern": f"ux_{r.key}", "improvement": "improvement"}[r.kind]
    where = f" On {len(routes)} pages: {', '.join(routes[:10])}" + (" and more." if len(routes) > 10 else ".") if len(routes) > 1 else ""
    files = [x for h in issue.hits for x in (h.screenshot_id, h.screen.capture.screenshot_evidence_id, h.screen.evidence_id) if x]
    data = {"confidence": r.confidence, "fix": r.fix, "expected": "", "actual": first.measured}
    if r.kind == "broken":
        data["dimension"] = _BROKEN[r.key]
    return Observation(
        key=issue.key, kind=kind, title=issue.title, detail=f"{first.measured}{where} Criterion: {r.criterion}.", page_url=first.screen.capture.url,
        role=first.screen.role, severity=r.severity, evidence_level=EvidenceLevel.DETERMINISTIC, evidence_ids=list(dict.fromkeys(files))[:MAX_EVIDENCE],
        reproduction=[f"Open {first.screen.route} as {first.screen.role} in a window of {first.screen.view} px.", first.measured], data=data)


def _store(db: Session, run: TestRun, o: Observation, *, impact: str, details: dict[str, Any], confidence: str | None = None) -> str | None:
    """`confidence` is given for what a model said, which is kept as a concern and marked as interpretation."""
    from ..defect_intelligence.service import process_observations

    ids = process_observations(db, run.id, [o])
    if not ids:
        return None
    f = db.get_one(Finding, ids[0])
    f.impact, f.root_cause = impact, {**(f.root_cause or {}), "ux": details}
    rejected = (f.verification or {}).get("verdict") == "rejected"
    if confidence and not rejected and f.classification in (FindingClassification.UNVERIFIED, FindingClassification.UX_CONCERN):
        f.classification, f.confidence, f.dimension = FindingClassification.UX_CONCERN, confidence, Dimension.UX
        f.evidence_level = EvidenceLevel.AI_INTERPRETATION
    db.flush()
    return f.id


def _close_gone(db: Session, run: TestRun, screens: list[Screen], issues: list[Issue], skip: Callable[[str, str], bool]) -> None:
    """A concern is gone when every page that showed it was looked at again in the same way and the rule was silent."""
    from ..defect_intelligence.service import close_if_fixed

    found = {f"obs:{i.key}"[:400] for i in issues}
    now = {(s.route, s.role, s.view): s for s in screens}
    for f in db.scalars(select(Finding).where(Finding.project_id == run.project_id, Finding.environment_id == run.environment_id,
                                              Finding.key.startswith("obs:ux:"), ~Finding.key.startswith("obs:ux:ai:"), Finding.status.in_(_OPEN))):
        about = (f.root_cause or {}).get("ux") or {}
        rule, places = about.get("rule", ""), about.get("screens") or []
        if f.key in found or not places or about.get("more_screens"):
            continue
        again = [now.get((p["route"], p["role"], p["viewport"])) for p in places]
        if any(s is None or not s.readable or skip(rule, s.route) for s in again):
            continue
        kind = _ACTION.get(rule)
        if kind and not all(any(i.kind == kind and i.outcome != "unknown" for i in s.capture.interactions) for s in again):
            continue
        close_if_fixed(db, run, f)


def _walk(db: Session, run: TestRun, screens: list[Screen], issues: list[Issue], missing: list[dict[str, str]]) -> tuple[list[str], str]:
    """Stores the walkthroughs. Returns the ids of the model's concerns, and what became of the model."""
    bundle = _discovery(db, run)
    if bundle is None:
        missing.append({"what": "Workflows", "reason": "There is no exploration of this environment, so no workflow is known."})
        return [], "not_needed"
    known = {(h.screen.route, ref) for i in issues for h in i.hits for ref in h.refs}
    able = ai.state(run)
    ids: list[str] = []
    states: list[str] = []
    todo = walkthrough.flows(bundle, screens)
    if not todo:
        missing.append({"what": "Workflows", "reason": "No sign-up, no form for a new entry and no checkout was found."})
    for flow in todo:
        row = db.scalar(select(Walkthrough).where(Walkthrough.project_id == run.project_id, Walkthrough.key == flow.key))
        if not flow.reached:
            missing.append({"what": flow.goal, "reason": "The way to this page was not seen, so only its last step was looked at."})
        same = row is not None and row.content_hash == flow.content_hash
        author, state = "system", able
        if same and row.author == "llm":  # nothing changed, so nobody has to look again
            walkthrough.keep_answers(flow, row.steps)
            author, state = "llm", "reused"
            for f in db.scalars(select(Finding).where(Finding.project_id == run.project_id, Finding.environment_id == run.environment_id,
                                                      Finding.key.startswith(f"obs:{ai.prefix(flow)}", autoescape=True), Finding.status.in_(("open", "triaged")))):
                f.last_run_id = run.id
                ids.append(f.id)
        elif able == "ready":
            result = ai.review(db, run, flow, known=known)
            state = result.state
            if state == "used":
                author = "llm"
                for c in result.concerns:
                    if fid := _store(db, run, c.observation, impact=c.impact, details=c.details, confidence=Confidence(c.confidence)):
                        ids.append(fid)
        states.append(state)
        if state in MODEL_REASON:
            missing.append({"what": f"The open questions of: {flow.goal}", "reason": MODEL_REASON[state]})
        if row is None:
            row = Walkthrough(organization_id=run.organization_id, project_id=run.project_id, key=flow.key, goal=flow.goal)
            db.add(row)
        row.run_id, row.goal, row.persona, row.steps = run.id, flow.goal, ai.PERSONA, flow.dump()
        row.author, row.content_hash = author, flow.content_hash
        db.flush()
    order = ("used", "reused", "failed", "no_pictures", "no_vision", "no_model", "off")
    return ids, next((s for s in order if s in states), "not_needed")


def _not_reviewed(db: Session, run: TestRun, screens: list[Screen], unreadable: int) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    jobs = [j for j in db.scalars(select(TestJob).where(TestJob.run_id == run.id, TestJob.operation == Operation.BROWSER_AUDIT).order_by(TestJob.id))
            if "ux" in ((j.payload.get("input") or {}).get("checks") or [])]
    seen = {s.capture.url for s in screens}
    for j in jobs:
        given, result = j.payload.get("input") or {}, j.result or {}
        output = result.get("output") or {}
        for x in output.get("skipped") or []:
            out.append({"what": str(x.get("url")), "reason": str(x.get("reason"))[:300]})
        named = seen | {str(x.get("url")) for x in output.get("skipped") or []}
        left = [u for u in given.get("urls") or [] if u not in named]
        if j.status != "completed":
            out.append({"what": f"{len(given.get('urls') or [])} page(s) as {given.get('role') or 'guest'}",
                        "reason": f"The page audit did not finish: {result.get('error') or j.status}"[:300]})
        elif left:
            out += [{"what": u, "reason": "The page led elsewhere, answered with an error, or the time was used up."} for u in left]
    if unreadable:
        out.append({"what": f"{unreadable} page(s)", "reason": "What was recorded could not be read."})
    for s in screens:
        where = f"{s.route} at {s.view}"
        if s.capture.opaque:
            out.append({"what": where, "reason": "A large part is a frame, a drawing or a closed component, which cannot be read."})
        if s.capture.truncated:
            out.append({"what": where, "reason": "The page has more elements than one capture holds. Only the first were judged."})
        out += [{"what": where, "reason": x} for x in s.capture.not_checked]
    return out


def review_run(db: Session, run_id: str) -> list[str]:
    """Ids of the findings that this run's screens support. Call it after the audits were ingested. Safe to repeat."""
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    screens, unreadable = load_screens(db, run)
    missing = _not_reviewed(db, run, screens, unreadable)
    if not screens and not missing:
        return []  # this run did not look at screens
    skip = _already_reported(db, run)
    issues = heuristics.review(screens, skip=skip)
    ids: list[str] = []
    for issue in issues[:MAX_FINDINGS]:
        places = _places(issue)
        details = {"rule": issue.rule.key, "criterion": issue.rule.criterion, "screens": places[:MAX_SCREENS_LISTED],
                   "more_screens": max(0, len(places) - MAX_SCREENS_LISTED), "elements": _elements(issue),
                   "measured": list(dict.fromkeys(h.measured for h in issue.hits))[:MAX_ELEMENTS_LISTED]}
        if fid := _store(db, run, observation(issue), impact=issue.rule.why, details=details):
            ids.append(fid)
    _close_gone(db, run, screens, issues, skip)
    model = "not_needed"
    if screens:
        more, model = _walk(db, run, screens, issues, missing)
        ids += more
    ids = list(dict.fromkeys(ids))
    left_out = issues[MAX_FINDINGS:]
    unique = list({(x["what"], x["reason"]): x for x in missing}.values())
    run.summary = {**run.summary, "ux": {
        "screens": len(screens), "pages": len({s.route for s in screens}), "finding_ids": ids, "model": model,
        "suppressed": [{"rule": i.rule.key, "title": i.title} for i in left_out], "not_reviewed": unique[:200], "more_not_reviewed": max(0, len(unique) - 200)}}
    db.flush()
    log.info("ux_reviewed", run_id=run.id, screens=len(screens), findings=len(ids), suppressed=len(left_out), model=model)
    return ids
