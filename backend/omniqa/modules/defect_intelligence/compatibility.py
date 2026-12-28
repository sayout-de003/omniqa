"""The same scenarios in other browsers, and what a difference means.

An execution's purpose holds the browser: `compat:firefox` for the first try, `recheck:firefox` for the repetition. A
failure that the main browser has too is the known defect and gets no second finding.
"""

from collections import defaultdict
from typing import Any

from omniqa_contracts.enums import ExecutionResultStatus as R
from omniqa_contracts.enums import FindingClassification
from omniqa_contracts.protocol import ScenarioResult
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Invalid, NotFound
from ...db.models import EvidenceAsset, Finding, Scenario, ScenarioExecution, ScenarioVersion, TestRun
from . import classify
from .correlate import SourceIndex

NAMES = {"chromium": "Chromium", "firefox": "Firefox", "webkit": "WebKit"}
FIRST, AGAIN = "compat", "recheck"
DEFAULT_LIMIT = 20
E = ScenarioExecution


def browser_of(purpose: str) -> str | None:
    stage, _, browser = purpose.partition(":")
    return browser if stage in (FIRST, AGAIN) and browser in NAMES else None


def check(db: Session, project_id: str, config: dict[str, Any]) -> None:
    ids = (config.get("compatibility") or {}).get("scenario_ids") or []
    rows = list(db.scalars(select(Scenario).where(Scenario.project_id == project_id, Scenario.id.in_(ids)))) if ids else []
    if len(rows) != len(set(ids)):
        raise NotFound("Scenario not found")
    if any(s.adapter != "browser" for s in rows):
        raise Invalid("Only browser scenarios can run in another browser.")


def _executions(db: Session, run_id: str, purpose: str) -> dict[str, ScenarioExecution]:
    return {e.scenario_version_id: e for e in db.scalars(select(E).where(E.run_id == run_id, E.purpose == purpose).order_by(E.id))}


def _chosen(db: Session, run: TestRun, cfg: dict[str, Any]) -> list[str]:
    limit = int(cfg.get("max_scenarios") or DEFAULT_LIMIT)
    if cfg.get("scenario_ids"):
        rows = db.execute(select(ScenarioVersion.id).join(Scenario, Scenario.id == ScenarioVersion.scenario_id).where(
            Scenario.id.in_(cfg["scenario_ids"]), ScenarioVersion.version == Scenario.current_version).order_by(Scenario.priority, Scenario.id))
    else:  # the most important ones that gave a result in the main browser
        rows = db.execute(select(E.scenario_version_id).join(Scenario, Scenario.id == E.scenario_id).where(
            E.run_id == run.id, E.purpose == "test", E.status.in_([R.PASSED, R.FAILED]), Scenario.adapter == "browser",
        ).order_by(Scenario.priority, Scenario.id))
    return [id_ for (id_,) in rows][:limit]


def _failed(e: ScenarioExecution | None) -> ScenarioResult | None:
    if e is None or not e.result:
        return None
    r = ScenarioResult.model_validate(e.result)
    return r if classify.is_application_failure(e.status, e.failure_classification, r) else None


def _same(a: ScenarioResult, b: ScenarioResult) -> bool:
    from .service import _same_failure

    return _same_failure(a, b)


def batches(db: Session, run_id: str, stage: str) -> dict[str, Any]:
    """What to run next: {"batches": [[purpose, version ids]], "problems": [...]}."""
    run = db.get_one(TestRun, run_id)
    cfg = run.config.get("compatibility") or {}
    out: dict[str, Any] = {"batches": [], "problems": []}
    main = _executions(db, run_id, "test")
    for browser in cfg.get("browsers") or []:
        if stage == "first":
            if chosen := _chosen(db, run, cfg):
                out["batches"].append([f"{FIRST}:{browser}", chosen])
            else:
                out["problems"].append(f"No browser scenario gave a result, so nothing was compared in {NAMES[browser]}.")
            continue
        tried = _executions(db, run_id, f"{FIRST}:{browser}")
        again = [v for v, e in tried.items() if (r := _failed(e)) and not ((m := _failed(main.get(v))) and _same(m, r))]
        if again:
            out["batches"].append([f"{AGAIN}:{browser}", again])
        stuck = [e for e in tried.values() if e.status not in (R.PASSED, R.FAILED)]
        if stuck:
            why = next((str(e.result["summary"]) for e in stuck if e.result and e.result.get("summary")), "the job did not finish")
            out["problems"].append(f"{len(stuck)} of {len(tried)} scenarios gave no result in {NAMES[browser]}: {why}")
    return out


def _version(r: ScenarioResult | None, browser: str) -> str:
    number = str((r.environment if r else {}).get("browser_version") or "")
    return f"{NAMES.get(browser, browser)} {number}".strip()


def _main_browser(e: ScenarioExecution | None) -> str:
    r = ScenarioResult.model_validate(e.result) if e and e.result else None
    return _version(r, str((r.environment if r else {}).get("browser") or "chromium"))


def investigate(db: Session, run: TestRun, index: SourceIndex | None) -> dict[str, bool]:
    """Findings for failures that only another browser has. Returns finding id -> new or reopened."""
    from . import service

    cfg = run.config.get("compatibility") or {}
    main = _executions(db, run.id, "test")
    findings: dict[str, bool] = {}
    counts: dict[str, dict[str, int]] = {}
    for browser in cfg.get("browsers") or []:
        tried, again = _executions(db, run.id, f"{FIRST}:{browser}"), _executions(db, run.id, f"{AGAIN}:{browser}")
        count: dict[str, int] = defaultdict(int)
        for version_id, e in tried.items():
            count["passed" if e.status == R.PASSED else "failed" if e.status == R.FAILED else "not_evaluated"] += 1
            here = _failed(e)
            if here is None:
                continue
            scenario, there = db.get_one(Scenario, e.scenario_id), main.get(version_id)
            usual = _failed(there)
            if usual and _same(usual, here):
                _note_shared(db, run, scenario, usual, _version(here, browser))
                continue
            repeat = again.get(version_id)
            judged = repeat is not None and repeat.status in (R.PASSED, R.FAILED)
            confirmed = judged and (second := _failed(repeat)) is not None and _same(here, second)
            failed = classify.failed_assertions(here)
            verdict = classify.judge(scenario.category, failed, reproduced=int(confirmed), attempted=int(judged), passed_before=False)
            flaky = verdict.classification == FindingClassification.FLAKY_TEST
            e.flaky = flaky
            name, usually = _version(here, browser), _main_browser(there)
            compared = (f"The same scenario passes in {usually}." if there and there.status == R.PASSED
                        else f"In {usually} it fails for another reason." if usual else f"It gave no result in {usually}.")
            lead = classify.lead_assertion(failed)
            spec = ScenarioSpec.model_validate(db.get_one(ScenarioVersion, version_id).spec)
            c = service._correlate_scenario(index, here, spec)
            page = next((s.url for s in reversed(here.steps) if s.url), "") or ""
            f, fresh = service._upsert(
                db, run, f"{'flaky:' if flaky else ''}compat:{browser}:{scenario.key}", verdict,
                title=f"{'Unstable' if flaky else 'Fails'} in {NAMES[browser]}: {scenario.title}",
                description=f"{name}: {here.summary} {compared}", page_url=page, expected=lead.expected or lead.assertion.description,
                actual=f"In {name}: {lead.actual}", reproduction=[f"Use {name}", *service._steps(spec)], feature_id=scenario.feature_id,
                scenario_id=scenario.id, reproduced_count=1 + int(confirmed), attempted_count=1 + int(judged),
                source_refs=[x.dump() for x in c.locations], root_cause=c.root_cause(),
                dimension=classify.dimension(category=scenario.category, rule_keys=spec.rule_keys, classification=verdict.classification),
                impact=service._impact(db, run.project_id, verdict, feature_id=scenario.feature_id, category=scenario.category,
                                       rule_keys=spec.rule_keys))
            service._attach(db, f, db.scalars(select(EvidenceAsset.id).where(
                EvidenceAsset.scenario_execution_id.in_([x.id for x in (e, repeat, there) if x is not None]))))
            findings[f.id] = fresh
        counts[browser] = {k: count[k] for k in ("passed", "failed", "not_evaluated")}
        _record_passes(db, run, browser, tried)
    if counts:
        run.summary = {**run.summary, "compatibility": counts}
    return findings


def _note_shared(db: Session, run: TestRun, scenario: Scenario, usual: ScenarioResult, name: str) -> None:
    f = db.scalar(select(Finding).where(Finding.project_id == run.project_id, Finding.key == classify.scenario_finding_key(scenario.key, usual)[:400]))
    note = f"It fails in {name} too."
    if f and note not in f.description:
        f.description = f"{f.description} {note}".strip()


def _record_passes(db: Session, run: TestRun, browser: str, tried: dict[str, ScenarioExecution]) -> None:
    from .service import close_if_fixed

    passed = {e.scenario_id for e in tried.values() if e.status == R.PASSED}
    if passed:
        for f in db.scalars(select(Finding).where(
                Finding.project_id == run.project_id, Finding.environment_id == run.environment_id, Finding.scenario_id.in_(passed),
                Finding.key.startswith(f"compat:{browser}:", autoescape=True), Finding.status.in_(["open", "triaged", "fixed"]))):
            close_if_fixed(db, run, f)


def config_for(key: str, scenario_id: str) -> dict[str, Any]:
    """Run configuration that repeats a finding's scenario in its browser. Empty for findings of the main browser."""
    parts = key.removeprefix("flaky:").split(":", 2)
    if parts[0] != "compat" or len(parts) < 3 or parts[1] not in NAMES:
        return {}
    return {"compatibility": {"browsers": [parts[1]], "scenario_ids": [scenario_id]}}
