"""Finds scenarios that no longer find an element, and proposes the element's new locator from the latest discovery.

A proposal is a guess by similarity. It changes nothing until a person approves it."""

import re
from collections.abc import Iterator
from difflib import SequenceMatcher
from typing import Any

from omniqa_contracts.discovery import ControlInfo, DiscoveryBundle
from omniqa_contracts.enums import ExecutionResultStatus, FailureClassification
from omniqa_contracts.scenario import ScenarioSpec, Target
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid
from ...db.models import MaintenanceSuggestion, Scenario, ScenarioExecution, ScenarioVersion, TestRun
from ..knowledge_graph.paths import normalize

MIN_RUNS = 2
MIN_SCORE, MARGIN = 0.6, 0.15
_MISSING = "No element matches"
_TEXT = ("input", "textarea")
_PRESS = ("button", "link", "menu", "checkbox", "radio", "other")
_KINDS = {"fill": _TEXT, "select": ("select",), "set_checked": ("checkbox", "radio"), "upload": ("file",), "click": _PRESS}


# ---------------------------------------------------------------- matching
def _words(s: str | None) -> str:
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s or "")
    return " ".join(re.findall(r"[^\W_]+", s.lower()))


def _alike(a: str | None, b: str | None) -> float:
    a, b = _words(a), _words(b)
    if not a or not b:
        return 0
    x, y = set(a.split()), set(b.split())
    shared = 0.85 if x <= y or y <= x else 0  # "Email" and "Email address"
    return max(SequenceMatcher(None, a, b).ratio(), shared)


def similarity(old: Target, c: ControlInfo) -> float:
    t = c.target
    names = [_alike(a, b) for a in (old.name, old.label, old.text) for b in (t.name, t.label, t.text, c.name)]
    ids = [_alike(old.test_id, t.test_id), _alike(old.css, t.css) if old.css and t.css else 0,
           _alike(old.css, c.field_name) if old.css else 0]
    return round(max([*names, *(0.95 * i for i in ids)]), 3)


def _controls(bundle: DiscoveryBundle, route: str) -> Iterator[ControlInfo]:
    for p in bundle.pages:
        if normalize(p.route or p.url) == route:
            yield from p.controls
            for f in p.forms:
                yield from f.fields
                if f.submit:
                    yield f.submit


def _key(t: Target) -> str:
    return t.model_dump_json(exclude={"description"})


def candidate(bundle: DiscoveryBundle, route: str, action: str, old: Target, others: list[Target]) -> tuple[Target | None, float, str]:
    """(new target, score, explanation). `others` are the targets of the scenario's other steps: those are taken."""
    found = {_key(c.target): c for c in _controls(bundle, route)}
    if not found:
        return None, 0, "The last discovery did not reach this page."
    if _key(old) in found:
        return None, 0, "The last discovery still saw this element. It may appear late, or only for another role."
    taken = {_key(t) for t in others}
    fitting = [c for k, c in found.items() if k not in taken and c.kind in _KINDS.get(action, ())]
    ranked = sorted(((similarity(old, c), c) for c in fitting), key=lambda x: -x[0])
    if not ranked or ranked[0][0] < MIN_SCORE:
        return None, ranked[0][0] if ranked else 0, "No element on this page is similar enough. If it was removed by mistake, this is a defect."
    if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < MARGIN:
        return None, ranked[0][0], "Several elements on this page are similar, so none is proposed."
    score, best = ranked[0]
    return best.target, score, f"The most similar element on this page is “{best.name or best.target.description or 'unnamed'}”."


# ---------------------------------------------------------------- finding the scenarios
def missing_step(result: dict[str, Any]) -> dict[str, Any] | None:
    return next((s for s in result.get("steps") or [] if s.get("status") == ExecutionResultStatus.BLOCKED
                 and str(s.get("error") or "").startswith(_MISSING)), None)


def _targets(value: Any) -> Iterator[Target]:
    for s in value:
        for name in ("target", "to"):
            if isinstance(t := getattr(s.do, name, None), Target):
                yield t


def suggest(db: Session, run_id: str) -> list[str]:
    """Ids of new or refreshed suggestions, for scenarios that were blocked at the same step in at least two runs in a row."""
    from ...workflows.activities import latest_discovery

    E = ScenarioExecution
    run = db.get(TestRun, run_id)
    blocked = {ex.scenario_id: ex for ex in db.scalars(select(E).where(
        E.run_id == run_id, E.purpose == "test", E.status == ExecutionResultStatus.BLOCKED,
        E.failure_classification == FailureClassification.TEST_DEFECT).order_by(E.id)) if missing_step(ex.result or {})}
    bundle, out = None, []
    for scenario_id, ex in blocked.items():
        scenario, version = db.get(Scenario, scenario_id), db.get(ScenarioVersion, ex.scenario_version_id)
        if scenario.state in ("archived", "disabled") or version.version != scenario.current_version:
            continue
        step = missing_step(ex.result)
        index = step["index"]
        runs: set[str] = set()
        for earlier in db.scalars(select(E).join(TestRun, TestRun.id == E.run_id).where(
                E.scenario_id == scenario_id, E.scenario_version_id == version.id, E.purpose == "test", E.id <= ex.id,
                TestRun.environment_id == run.environment_id).order_by(E.id.desc()).limit(20)):
            missed = missing_step(earlier.result or {})
            if not missed or missed["index"] != index:
                break
            runs.add(earlier.run_id)
        spec = ScenarioSpec.model_validate(version.spec)
        if len(runs) < MIN_RUNS or spec.adapter != "browser" or index >= len(spec.steps):
            continue
        do = spec.steps[index].do
        if do.action not in _KINDS:  # for example a drag, which has two elements
            continue
        S = MaintenanceSuggestion
        row = db.scalar(select(S).where(S.scenario_id == scenario_id, S.scenario_version == version.version, S.step_index == index))
        if row and row.status != "pending":
            continue
        bundle = bundle or latest_discovery(db, run)
        route = normalize(step.get("url") or "")
        others = [t for i, s in enumerate(spec.steps) if i != index for t in _targets([s]) if _key(t) != _key(do.target)]
        new, score, why = (candidate(bundle, route, do.action, do.target, others) if bundle
                           else (None, 0, "There is no discovery of this environment yet."))
        if row is None:
            row = S(organization_id=run.organization_id, project_id=run.project_id, scenario_id=scenario_id,
                    scenario_version=version.version, step_index=index, old_target=do.target.model_dump(mode="json"), blocked_runs=0)
            db.add(row)
        row.run_id, row.blocked_runs, row.page_route = run_id, len(runs), route
        row.new_target = new.model_dump(mode="json") if new else None
        row.score, row.reason = score, why
        db.flush()
        out.append(row.id)
    return out


# ---------------------------------------------------------------- the decision
def _replace(value: Any, old: dict[str, Any], new: dict[str, Any]) -> Any:
    if value == old:
        return new
    if isinstance(value, dict):
        return {k: _replace(v, old, new) for k, v in value.items()}
    return [_replace(v, old, new) for v in value] if isinstance(value, list) else value


def approve(db: Session, row: MaintenanceSuggestion, target: Target | None, user_id: str | None, author: str) -> None:
    """Writes a new version with the new locator everywhere the old one was used. `target` overrides the proposed one."""
    from ..scenarios.service import add_version, current

    if row.status != "pending":
        raise Conflict(f"This suggestion is already {row.status}")
    scenario = db.get(Scenario, row.scenario_id)
    if scenario.current_version != row.scenario_version or scenario.state == "archived":
        raise Conflict("The scenario was changed since. Run it again.", code="stale_version")
    new = target.model_dump(mode="json") if target else row.new_target
    if new is None:
        raise Invalid("No element is proposed. Send the new locator yourself.")
    spec = current(db, scenario).spec
    changed = _replace(spec, row.old_target, new)
    if changed == spec:
        raise Conflict("The new locator is the same as the old one")
    add_version(db, scenario, ScenarioSpec.model_validate(changed), author)
    row.new_target, row.status, row.decided_by = new, "approved", user_id
    db.flush()


def outdated(row: MaintenanceSuggestion, scenario: Scenario) -> bool:
    return row.status == "pending" and row.scenario_version != scenario.current_version
