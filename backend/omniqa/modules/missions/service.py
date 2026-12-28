"""Missions: exploration with an objective, in rounds of one run.

A round picks ideas (`next_round`), the workflow runs their scenarios like any others, and `finish_round` records what became
of each idea. `held`: the application did what the idea expects. `refuted`: it did not, twice. An idea that failed once
stays `open`. Every function is safe to repeat, because Temporal may run an activity again.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.enums import TERMINAL_RUN, EvidenceType, FailureClassification, RunStatus
from omniqa_contracts.enums import ExecutionResultStatus as R
from omniqa_contracts.protocol import ScenarioResult
from omniqa_contracts.scenario import ScenarioSpec
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ...core.errors import AppError, Conflict, Invalid, NotFound
from ...core.ids import new_id
from ...db import models as m
from ..scenarios.generators import Facts, generate
from .objectives import _COMMON, Known, Scope, match, personas_in, stem, words
from .presets import BY_KEY, DEFAULT_PERSONAS, STRATEGIES, TECHNIQUE_WORDS
from .scoring import RISK, Memory, Signals, combine, pick, score
from .techniques import PREFIX, Idea, all_ideas, other_way_in, variations
from .workflows import Workflow, main_workflows

STOPPED_BY_PERSON = "Stopped by a person."
BLOCKED_ROUNDS = 2  # in a row, before a mission gives up
# How long a discovery is good for. Without a version nobody knows whether the application changed.
FRESH_SAME_VERSION, FRESH_UNKNOWN = timedelta(days=14), timedelta(hours=24)
VERDICT = (R.PASSED, R.FAILED)


def of_run(db: Session, run_id: str) -> m.Mission:
    mission = db.scalar(select(m.Mission).where(m.Mission.run_id == run_id))
    if mission is None:
        raise NotFound("Mission not found")
    return mission


def _hypotheses(db: Session, mission: m.Mission) -> list[m.MissionHypothesis]:
    return list(db.scalars(select(m.MissionHypothesis).where(m.MissionHypothesis.mission_id == mission.id).order_by(m.MissionHypothesis.id)))


# ---------------------------------------------------------------- creation and control
def create(db: Session, *, organization_id: str, project_id: str, environment_id: str, objective: str, preset: str | None, mode: str,
           strategies: list[str], personas: list[str], feature_ids: list[str], max_rounds: int, max_scenarios: int, config: dict[str, Any],
           repository_id: str | None = None, commit_sha: str | None = None, branch: str | None = None, trigger: str = "manual",
           created_by: str | None = None, author_id: str | None = None, idempotency_key: str | None = None) -> tuple[m.Mission, m.TestRun, bool]:
    """The caller commits and then calls test_runs.service.start_workflow. Returns whether the mission is new."""
    from ..mobile.service import platform_of
    from ..test_runs.service import create_run

    ready = BY_KEY.get(preset) if preset else None
    if preset and ready is None:
        raise Invalid("Unknown ready-made objective")
    if ready and ready["needs_feature"] and not feature_ids:
        raise Invalid("Choose the feature that this objective is about.", code="feature_required")
    objective = objective.strip() or (ready["objective"] if ready else "")
    if not objective:
        raise Invalid("Say in plain words what the mission should find out, or choose a ready-made objective.")
    env = db.scalar(select(m.Environment).where(m.Environment.id == environment_id, m.Environment.organization_id == organization_id,
                                                m.Environment.project_id == project_id))
    if env is None:
        raise NotFound("Environment not found")
    if not env.base_url or platform_of(db, env):
        raise Invalid("Missions explore web applications. This environment has no web address.", code="web_only")
    wanted = list(dict.fromkeys(feature_ids))
    known = set(db.scalars(select(m.Feature.id).where(m.Feature.project_id == project_id, m.Feature.id.in_(wanted)))) if wanted else set()
    if len(known) != len(wanted):
        raise NotFound("Feature not found")

    run = create_run(db, organization_id=organization_id, project_id=project_id, environment_id=environment_id, kind="mission", trigger=trigger,
                     config=config, repository_id=repository_id, commit_sha=commit_sha, branch=branch, created_by=created_by,
                     idempotency_key=idempotency_key)
    if existing := db.scalar(select(m.Mission).where(m.Mission.run_id == run.id)):
        return existing, run, False
    if run.kind != "mission":
        raise Conflict("This idempotency key was used for another run.")
    row = m.Mission(
        organization_id=organization_id, project_id=project_id, environment_id=environment_id, run_id=run.id, objective=objective, mode=mode,
        strategies=strategies or (ready["strategies"] if ready else list(STRATEGIES)),
        personas=personas or personas_in(objective) or (ready["personas"] if ready else DEFAULT_PERSONAS), feature_ids=wanted,
        max_rounds=max_rounds, max_scenarios=max_scenarios, summary={"preset": preset} if preset else {}, created_by=author_id)
    db.add(row)
    db.flush()
    return row, run, True


def stop(db: Session, mission: m.Mission) -> None:
    """No further idea is tried. What was found is still reproduced and investigated. A mission that never began is cancelled."""
    from ..test_runs import service as runs

    run = db.get(m.TestRun, mission.run_id) if mission.run_id else None
    if mission.status in ("finished", "stopped") or run is None or run.status in TERMINAL_RUN:
        raise Conflict("This mission has already ended.")
    mission.status, mission.stop_reason = "stopped", STOPPED_BY_PERSON
    if run.started_at is None:
        runs.cancel(db, run)
    else:
        runs.emit(db, run.id, "mission.stopped", "The mission was stopped. What it found is still being checked.")


def is_stopped(db: Session, run: m.TestRun) -> bool:
    return run.kind == "mission" and db.scalar(select(m.Mission.status).where(m.Mission.run_id == run.id)) == "stopped"


def add_hypothesis(db: Session, mission: m.Mission, *, text: str, feature_id: str | None) -> m.MissionHypothesis:
    if mission.status not in ("planned", "running"):
        raise Conflict("This mission has already ended. Start a new one to try this idea.")
    waiting = db.scalar(select(func.count()).select_from(m.MissionHypothesis).where(
        m.MissionHypothesis.mission_id == mission.id, m.MissionHypothesis.author == "user", m.MissionHypothesis.round == 0))
    if waiting >= 50:
        raise Conflict("50 ideas are already waiting. They are tried in the next rounds.")
    if feature_id:
        f = db.get(m.Feature, feature_id)
        if f is None or f.project_id != mission.project_id:
            raise NotFound("Feature not found")
    row = m.MissionHypothesis(organization_id=mission.organization_id, mission_id=mission.id, round=0, text=text.strip(), author="user",
                              basis=f"Suggested by a person{f' for the feature {f.name}' if feature_id else ''}.",
                              subject=f"feature:{feature_id}" if feature_id else "")
    db.add(row)
    db.flush()
    return row


def annotate(db: Session, mission: m.Mission, *, kind: str, text: str, feature_id: str | None, finding_id: str | None,
             author_id: str | None) -> m.Annotation:
    for model, id_ in ((m.Feature, feature_id), (m.Finding, finding_id)):
        row = db.get(model, id_) if id_ else None
        if id_ and (row is None or row.project_id != mission.project_id):
            raise NotFound(f"{model.__name__} not found")
    note = m.Annotation(organization_id=mission.organization_id, project_id=mission.project_id, mission_id=mission.id, feature_id=feature_id,
                        finding_id=finding_id, kind=kind, text=text.strip(), author_id=author_id)
    db.add(note)
    db.flush()
    return note


# ---------------------------------------------------------------- the workflow's questions
def needs_discovery(db: Session, run_id: str) -> tuple[bool, str]:
    """Also marks the mission as running, as this is its first step."""
    run = db.get_one(m.TestRun, run_id)
    mission = of_run(db, run_id)
    if mission.status == "planned":
        mission.status = "running"
    if mission.status == "stopped":
        return False, STOPPED_BY_PERSON
    A = m.EvidenceAsset
    last = db.scalar(select(A).where(A.project_id == run.project_id, A.environment_id == run.environment_id,
                                     A.type == EvidenceType.DISCOVERY_BUNDLE).order_by(A.id.desc()).limit(1))
    if last is None:
        return True, "The application has not been explored yet."
    if last.run_id == run.id:
        return False, "This run has explored the application."
    if run.application_version:
        if last.application_version != run.application_version:
            return True, "This version has not been explored yet."
        limit = FRESH_SAME_VERSION
    else:
        limit = FRESH_UNKNOWN
    if m.now() - last.created_at > limit:
        return True, "The last exploration is too old."
    return False, "The last exploration is recent enough."


@dataclass
class World:
    """Everything that a round looks at, read once."""

    run: m.TestRun
    mission: m.Mission
    facts: Facts
    bundle: DiscoveryBundle
    flows: list[Workflow]
    features: list[m.Feature]
    rules: list[m.BusinessRule]
    scope: Scope
    signals: Signals
    earlier: list[tuple[m.MissionHypothesis, m.Scenario, ScenarioSpec, m.ScenarioExecution | None]]
    last: dict[str, str]  # scenario id -> status of its last execution
    by_key: dict[str, m.Feature] = field(default_factory=dict)
    model_problem: str = ""

    def feature(self, key: str | None) -> m.Feature | None:
        while key:
            if f := self.by_key.get(key):
                return f
            key = key.rsplit(".", 1)[0] if key.count(".") > 1 else None
        return None

    def weight(self, i: Idea) -> float:
        """0 = outside the objective."""
        if not self.scope.weights:
            return 1.0
        found = [self.feature(k) for k in i.feature_keys]
        return max((self.scope.weights.get(f.id, 0.0) for f in found if f), default=0.0)


def _latest_bundle(db: Session, run: m.TestRun) -> DiscoveryBundle | None:
    from ...workflows.activities import latest_discovery

    bundle = latest_discovery(db, run)
    return bundle if bundle and not bundle.base_url.startswith("app://") else None


def _last_results(db: Session, run: m.TestRun) -> dict[str, tuple[str, bool]]:
    """scenario id -> (status, flaky) of the last test in this environment, before this run."""
    E = m.ScenarioExecution
    rows = db.execute(select(E.scenario_id, E.status, E.flaky).join(m.TestRun, m.TestRun.id == E.run_id).where(
        E.project_id == run.project_id, E.purpose == "test", E.run_id != run.id, m.TestRun.environment_id == run.environment_id,
        E.status.in_([*VERDICT, R.BLOCKED])).distinct(E.scenario_id).order_by(E.scenario_id, E.id.desc()))
    return {sid: (status, flaky) for sid, status, flaky in rows}


def _load(db: Session, run: m.TestRun, mission: m.Mission, bundle: DiscoveryBundle) -> World:
    from ..business_rules.service import usable
    from ..scenarios.service import _source_routes

    facts = Facts(bundle, _source_routes(db, run.project_id))
    features = list(db.scalars(select(m.Feature).where(m.Feature.project_id == run.project_id)))
    by_id = {f.id: f for f in features}
    by_key = {f.key: by_id.get(f.merged_into_id or f.id, f) for f in features}
    active = [f for f in features if f.review not in ("excluded", "merged")]
    rules = usable(db, run.project_id)
    last = _last_results(db, run)
    earlier = _earlier(db, run, mission)
    world = World(run, mission, facts, bundle, main_workflows(facts), active, rules, Scope(), Signals(), earlier,
                  {k: ("failed" if flaky else status) for k, (status, flaky) in last.items()}, by_key)
    world.scope = _scope(world)
    world.signals = _signals(db, world)
    return world


def _scope(w: World) -> Scope:
    from ..knowledge_graph.paths import area

    texts: dict[str, list[str]] = {}
    for p in w.facts.pages:
        if f := w.feature(area(p.route)[0]):
            texts.setdefault(f.id, []).extend([p.title, p.heading])
    for r in w.rules:
        if r.feature_id:
            texts.setdefault(r.feature_id, []).append(r.statement)
    known = [Known(f.id, f.key, f.name, f.parent_id, tuple(texts.get(f.id, ()))) for f in w.features]
    ready = BY_KEY.get(w.mission.summary.get("preset") or "")
    search = ready["words"] if ready and w.mission.objective == ready["objective"] else None
    return match(w.mission.objective, known, chosen=w.mission.feature_ids, search=search)


def _signals(db: Session, w: World) -> Signals:
    """Risk of each feature with its reasons, what was tested, and what earlier missions and rounds saw."""
    from ..application_model.service import risk_patterns
    from ..regression.service import affected_features
    from ..test_design.service import priority

    run, s = w.run, Signals()
    value = priority(db, run.project_id)
    changed = affected_features(db, run.project_id, run.config["changed_files"]) if run.config.get("changed_files") else set()
    defects = Counter(db.scalars(select(m.Finding.feature_id).where(
        m.Finding.project_id == run.project_id, m.Finding.feature_id.is_not(None), m.Finding.status != "dismissed",
        m.Finding.classification.not_in(["flaky_test", "unverified", "improvement", "expected_behavior"]))))
    ruled = Counter(r.feature_id for r in w.rules if r.feature_id)
    warned = {a.feature_id: a.text for a in db.scalars(select(m.Annotation).where(
        m.Annotation.project_id == run.project_id, m.Annotation.kind == "risk", m.Annotation.feature_id.is_not(None)))}
    patterns = risk_patterns(db, run.project_id)
    for f in w.features:
        reasons = []
        parts = [RISK.get(f.risk, 0.4), 0.4 * value.get(f.id, 0.0)]
        if f.risk in ("critical", "high"):
            reasons.append(f"{f.name} has a {f.risk} risk")
        if changed is None or f.key in (changed or ()):
            parts.append(0.5)
            reasons.append("The change may affect it" if changed is None else "It depends on changed files")
        if n := defects[f.id]:
            parts.append(min(0.6, 0.3 * n))
            reasons.append(f"{n} {'defect was' if n == 1 else 'defects were'} found here before")
        if f.id in warned:
            parts.append(0.6)
            reasons.append(f"A person warned about it: {warned[f.id][:120]}")
        if hit := next((p for p in patterns if _touches(p, f)), None):
            parts.append(0.4)
            reasons.append(f"Known risk of such applications: {hit.title}")
        if ruled[f.id]:
            parts.append(0.2)
        s.risk[f.key] = combine(*parts)
        s.risk_reasons[f.key] = reasons
    # A capability that was not recorded, or was merged, has the risk of the feature that stands for it.
    for key, f in w.by_key.items():
        if key not in s.risk and f.key in s.risk:
            s.risk[key], s.risk_reasons[key] = s.risk[f.key], s.risk_reasons[f.key]

    passed = [i for i, status in w.last.items() if status == R.PASSED]
    done = set(db.scalars(select(m.Scenario.feature_id).where(m.Scenario.id.in_(passed)).distinct())) if passed else set()
    s.tested = {f.key for f in w.features if f.id in done}
    for row in db.scalars(select(m.ExplorationMemory).where(m.ExplorationMemory.project_id == run.project_id)):
        if row.last_run_id != run.id:
            same = row.commit_sha == run.commit_sha
            s.memory[row.subject, row.technique] = Memory(row.times, row.last_outcome, same)
    for h, _, _, e in w.earlier:
        if e is not None and e.status == R.FAILED:
            s.suspicious_subjects.add(h.subject)
            s.suspicious_techniques.add(h.technique)
        elif e is not None and e.status == R.BLOCKED and e.job_id:
            s.blocked_subjects.add(h.subject)
    return s


def _touches(pattern: Any, f: m.Feature) -> bool:
    hit = words(f"{f.name} {f.key.replace('area.', ' ').replace('.', ' ')}").keys()
    return any(s in hit for s in words(" ".join(getattr(pattern, "applies_to", None) or [pattern.title])))


def _earlier(db: Session, run: m.TestRun, mission: m.Mission):
    """This mission's ideas so far, with their scenario and its first execution."""
    H, S, V, E = m.MissionHypothesis, m.Scenario, m.ScenarioVersion, m.ScenarioExecution
    ran = {e.scenario_id: e for e in db.scalars(select(E).where(E.run_id == run.id, E.purpose == "test").order_by(E.id.desc()))}
    out = []
    for h, s, v in db.execute(select(H, S, V).join(S, S.id == H.scenario_id).join(V, (V.scenario_id == S.id) & (V.version == S.current_version))
                              .where(H.mission_id == mission.id, H.round > 0).order_by(H.id)):
        e = ran.get(s.id)
        if e is not None and e.scenario_version_id != v.id:  # edited since: what ran is what counts
            v = db.get(V, e.scenario_version_id)
        out.append((h, s, ScenarioSpec.model_validate(v.spec), e))
    return out


# ---------------------------------------------------------------- a round
def next_round(db: Session, run_id: str, round: int) -> list[str]:
    """Scenario version ids to run now. Empty = the mission is over, and its stop_reason says why."""
    run, mission = db.get_one(m.TestRun, run_id), of_run(db, run_id)
    planned = mission.summary.get("rounds") or {}
    if str(round) in planned:  # the activity runs again
        return planned[str(round)]["versions"]
    if mission.status == "stopped":
        return []
    earlier = _earlier(db, run, mission)
    if reason := _limit(db, run, mission, earlier, round):
        return _stop(db, run, mission, *reason, round)
    bundle = _latest_bundle(db, run)
    if bundle is None or not bundle.pages:
        return _stop(db, run, mission, "unknown_application", "Nothing is known about the application, because no exploration of it succeeded.", round)

    w = _load(db, run, mission, bundle)
    left_rounds = mission.max_rounds - round + 1
    room = mission.max_scenarios - len(earlier)
    size = min(room, -(-room // left_rounds))
    people = [h for h in _hypotheses(db, mission) if h.author == "user" and h.round == 0]
    # Nothing of the mission is written before this returns: a model may take minutes, and a person must be able to stop it.
    ideas, notes = _candidates(db, w, people)
    if outside := sum(w.weight(i) == 0 for i in ideas):
        notes["outside_objective"] += outside
    chosen = _choose(w, ideas, people, size, round)
    mission.summary = {**mission.summary, "scope": w.scope.dump()}
    if not chosen:
        what = "for this objective " if w.scope.weights else ""
        return _stop(db, run, mission, "nothing_new", f"Nothing new {what}is worth trying."
                     + (f" {sum(notes.values())} ideas were left out: {_told(notes)}." if notes else ""), round)

    versions = _store(db, w, chosen, round)
    db.refresh(mission, ["status"])
    if mission.status == "stopped":  # by a person, while the ideas were being chosen
        for h in _hypotheses(db, mission):
            if h.round == round:
                h.outcome = "not_run"
        versions = []
    mission.summary = {**mission.summary, "rounds": {**planned, str(round): {
        "versions": versions, "considered": len(ideas), "left_out": dict(notes), "model_problem": w.model_problem}}}
    from ..test_runs.service import emit

    emit(db, run.id, "mission.round", f"Round {round}: {len(versions)} ideas to try.", {"round": round, "ideas": len(versions)})
    return versions


def _limit(db: Session, run: m.TestRun, mission: m.Mission, earlier: list, round: int) -> tuple[str, str] | None:
    from ..usage.service import RUN_METERS, remaining_budget

    if round > mission.max_rounds:
        return "rounds", f"The limit of {mission.max_rounds} rounds is reached."
    if len(earlier) >= mission.max_scenarios:
        return "scenarios", f"The limit of {mission.max_scenarios} scenarios is reached."
    left = remaining_budget(db, organization_id=run.organization_id, project_id=run.project_id)
    if any(left[x] is not None and left[x] <= 0 for x in RUN_METERS):
        return "budget", "This month's budget is used up."
    recent = [[e for h, _, _, e in earlier if h.round == n] for n in range(max(1, round - BLOCKED_ROUNDS), round)]
    if len(recent) == BLOCKED_ROUNDS and all(r and all(e is not None and e.status not in VERDICT for e in r) for r in recent):
        why = Counter(str((e.result or {}).get("summary") or "")[:200] for r in recent for e in r).most_common(1)[0][0]
        return "blocked", f"In the last {BLOCKED_ROUNDS} rounds no scenario could be evaluated." + (f" Most often: {why}" if why else "")
    return None


def _stop(db: Session, run: m.TestRun, mission: m.Mission, rule: str, reason: str, round: int) -> list[str]:
    from ..test_runs.service import emit

    if not mission.stop_reason:
        mission.stop_reason = reason
        mission.summary = {**mission.summary, "stop": {"rule": rule, "round": round}}
        emit(db, run.id, "mission.round", reason, {"round": round, "rule": rule})
    return []


_LEFT_OUT = {
    "observe_only": "the project is in Observe mode", "production_needs_approval": "they change data in production",
    "destructive_needs_approval": "they may delete or overwrite data, which is not allowed here", "excluded_path": "their address is excluded",
    "feature_excluded": "their feature is excluded", "proves_nothing": "they would prove nothing", "set_aside": "a person set the scenario aside",
    "outside_objective": "they are outside the objective", "quarantined": "the scenario is quarantined",
}


def _told(notes: dict[str, int]) -> str:
    return "; ".join(f"{n} because {_LEFT_OUT.get(k, k.replace('_', ' '))}" for k, n in sorted(notes.items(), key=lambda x: -x[1])[:4])


def _candidates(db: Session, w: World, people: list[m.MissionHypothesis]) -> tuple[list[Idea], Counter]:
    """Every idea that may run here and was not tried in this mission. Counts what was left out, and why."""
    from ..scenarios.service import MACHINE
    from ..test_design.service import review
    from .agent import propose

    strategies = w.mission.strategies
    rows, edited = {}, set()
    for s, v in db.execute(select(m.Scenario, m.ScenarioVersion).join(
        m.ScenarioVersion, (m.ScenarioVersion.scenario_id == m.Scenario.id) & (m.ScenarioVersion.version == m.Scenario.current_version)).where(
        m.Scenario.project_id == w.run.project_id)):
        rows[s.key] = (s, ScenarioSpec.model_validate(v.spec))
        if s.state != "draft" or s.origin == "manual" or v.author not in MACHINE:
            edited.add(s.key)  # a person's version is never replaced by a generated one
    ideas = [*_reactions(w), *all_ideas(w.facts, strategies, w.mission.personas, w.flows), *_known_scenarios(db, w, rows, strategies)]
    if w.run.config.get("use_llm", True):
        tried = [{"idea": h.text, "technique": h.technique, "result": e.status if e else "not run",
                  "detail": str((e.result or {}).get("summary") or "")[:200] if e else ""} for h, _, _, e in w.earlier]
        try:
            ideas = [*propose(db, w.run, w.facts, objective=w.mission.objective, people=people, tried=tried, rules=w.rules), *ideas]
        except AppError as e:  # the ideas that need no model are still worth trying
            w.model_problem = f"The model proposed nothing: {e.message}"

    allowed = _policy(db, w)
    tried_ids, tried_keys = {s.id for _, s, _, _ in w.earlier}, {s.key for _, s, _, _ in w.earlier}
    out: dict[str, Idea] = {}
    notes: Counter = Counter()
    for i in ideas:
        if i.scenario_id in tried_ids or i.spec.key in tried_keys or i.spec.key in out:
            continue
        stored = rows.get(i.spec.key)
        if stored and i.scenario_id is None:
            row, spec = stored
            if row.state in ("disabled", "archived"):
                notes["set_aside"] += 1
                continue
            if i.spec.key in edited:
                i.spec = spec
            i.scenario_id, i.last_status = row.id, w.last.get(row.id)
        if reason := allowed(i, stored[0] if stored else None):
            notes[reason] += 1
        elif i.spec.key not in edited and review(i.spec):
            notes["proves_nothing"] += 1
        else:
            out[i.spec.key] = i
    return list(out.values()), notes


def _policy(db: Session, w: World):
    """The same rules that decide which scenarios any other run may use."""
    from ..scenarios.service import _blocked

    env, project = db.get_one(m.Environment, w.run.environment_id), db.get_one(m.Project, w.run.project_id)
    excluded = {f.id for f in w.by_key.values() if f.review == "excluded"}
    excluded |= {f.id for f in w.by_key.values() if f.parent_id in excluded}
    routes = [r for r in project.exclude_patterns if r]

    def refuse(i: Idea, row: m.Scenario | None) -> str | None:
        f = w.feature(i.spec.feature_key)
        row = row or m.Scenario(quarantined=False, state="draft", category=str(i.spec.category), feature_id=f.id if f else None)
        return _blocked(w.run, env, project, row, i.spec, excluded, routes)

    return refuse


def _reactions(w: World) -> list[Idea]:
    """Another way to what was blocked, and other conditions for what failed."""
    out = []
    flows = {f.subject: f for f in w.flows}
    for h, s, spec, e in w.earlier:
        if e is None:
            continue
        if e.status == R.FAILED:
            keys = tuple(k for k in (spec.feature_key,) if k)
            out += variations(w.facts, spec, h.subject or s.key, keys)
        elif e.status == R.BLOCKED and e.job_id and h.subject in flows:
            out += other_way_in(flows[h.subject])
    return out


def _known_scenarios(db: Session, w: World, rows: dict[str, tuple[m.Scenario, ScenarioSpec]], strategies: list[str]) -> list[Idea]:
    """`goal`: workflows and rules that have a scenario. `regression`: what failed the last time, or depends on changed code."""
    from ..regression.service import select_scenarios

    out = []
    changed = w.run.config.get("changed_files")
    affected = set(select_scenarios(db, w.run.project_id, changed)) if changed else set()
    if "goal" in strategies or "regression" in strategies:
        for s, spec in rows.values():
            if s.state in ("disabled", "archived") or spec.adapter not in ("browser", "api"):
                continue
            last = w.last.get(s.id)
            again = last in (R.FAILED, R.BLOCKED) or s.id in affected
            if "goal" not in strategies and not again:
                continue
            if s.key.startswith(PREFIX) and not again and s.state != "approved":
                continue  # its technique brings it back when it is worth it
            out.append(_existing("regression" if again and "regression" in strategies else "goal", spec, s.id, last))
    if "goal" in strategies:
        out += [_existing("goal", spec, None, None) for spec in generate(w.bundle, w.facts.source_routes) if spec.key not in rows and spec.priority <= 2]
    return out


def _existing(strategy: str, spec: ScenarioSpec, scenario_id: str | None, last: str | None) -> Idea:
    subject = spec.rule_keys[0] if spec.rule_keys else spec.key
    why = "It tests a business rule" if spec.rule_keys else "It is part of what the application has to do"
    impact = {"critical": 1.0, "high": 0.8, "medium": 0.55, "low": 0.3}.get(spec.risk, 0.2)
    return Idea(strategy, (spec.technique or "main_workflow")[:40], subject[:400], spec.title, spec.hypothesis, why,
                (spec.feature_key,) if spec.feature_key else (), spec, impact, spec.persona, scenario_id, last_status=last)


# ---------------------------------------------------------------- choosing
def _choose(w: World, ideas: list[Idea], people: list[m.MissionHypothesis], size: int, round: int) -> list[tuple[float, Idea, m.MissionHypothesis | None]]:
    """People's ideas first in guided mode. In autonomous mode they compete, with an advantage."""
    chosen: list[tuple[float, Idea, m.MissionHypothesis | None]] = []
    guided = w.mission.mode == "guided"
    pool = list(ideas)
    waiting = []
    for h in people:
        i = _answer(w, h, pool)
        if i is None:
            h.round, h.outcome = round, "not_run"
            h.basis += " No known page, form or scenario matches these words, so it could not be turned into a test."
            continue
        pool.remove(i)
        value = score(i, w.signals)
        i.reasons.insert(0, h.basis.rstrip("."))
        waiting.append((value if guided else min(1.0, value * 1.5), i, h))
    if guided:
        chosen, waiting = waiting[:size], waiting[size:]
    rest = pick([i for i in pool if w.weight(i) > 0], w.signals, max(0, size - len(chosen)), w.weight)
    ranked = sorted([*waiting, *((v, i, None) for v, i in rest)], key=lambda x: -x[0]) if not guided else [(v, i, None) for v, i in rest]
    return [*chosen, *ranked[:size - len(chosen)]]


def _answer(w: World, h: m.MissionHypothesis, pool: list[Idea]) -> Idea | None:
    """The idea that comes closest to what a person wrote. A model's scenario that was written for it wins."""
    if direct := next((i for i in pool if i.answers == h.id), None):
        return direct
    asked = words(h.text).keys() - _COMMON
    feature = h.subject.removeprefix("feature:") if h.subject.startswith("feature:") else None
    best: tuple[float, Idea] | None = None
    for i in pool:
        ids = {f.id for k in i.feature_keys if (f := w.feature(k))} | {f.parent_id for k in i.feature_keys if (f := w.feature(k)) and f.parent_id}
        if feature and feature not in ids:
            continue
        names = " ".join(f.name for k in i.feature_keys if (f := w.feature(k)))
        about = asked & words(f"{names} {' '.join(i.feature_keys).replace('area.', ' ')}").keys()
        how = asked & {stem(x) for x in TECHNIQUE_WORDS.get(i.technique, "").split()}
        said = asked & words(f"{i.expect} {i.doubt}").keys()
        if not feature and not about:
            continue
        value = 3 * len(about) + 2 * len(how) + 0.5 * len(said) + score(i, w.signals)
        if best is None or value > best[0]:
            best = (value, i)
    return best[1] if best else None


def _store(db: Session, w: World, chosen: list[tuple[float, Idea, m.MissionHypothesis | None]], round: int) -> list[str]:
    from ..scenarios.service import current, store_generated

    run = w.run
    for origin, author in (("llm", "llm"), ("generated", "system")):
        specs = [i.spec for _, i, _ in chosen if i.author == author and not (i.strategy in ("goal", "regression") and i.scenario_id)]
        if specs:
            store_generated(db, organization_id=run.organization_id, project_id=run.project_id, specs=specs, origin=origin)
    rows = {s.key: s for s in db.scalars(select(m.Scenario).where(
        m.Scenario.project_id == run.project_id, m.Scenario.key.in_([i.spec.key for _, i, _ in chosen])))}
    versions = []
    for value, i, h in chosen:
        s = rows[i.spec.key]
        why = ". ".join(dict.fromkeys(x.rstrip(".") for x in [i.why, *i.reasons] if x)) + "."
        if h is None:
            h = m.MissionHypothesis(organization_id=run.organization_id, mission_id=w.mission.id, text=i.expect, author=i.author)
            db.add(h)
        elif i.expect:
            why += f" Tested as: {i.expect}"
        h.round, h.basis, h.technique, h.subject = round, why[:4000], i.technique[:40], i.subject[:400]
        h.scenario_id, h.priority = s.id, value
        versions.append(current(db, s).id)
    db.flush()
    return list(dict.fromkeys(versions))


# ---------------------------------------------------------------- results
def finish_round(db: Session, run_id: str, round: int, *, measure: bool = True) -> None:
    """Called after the round, and again after reproduction: only then can an idea be refuted."""
    run, mission = db.get_one(m.TestRun, run_id), of_run(db, run_id)
    changed = False
    for h, s, _, e in _earlier(db, run, mission):
        if h.round != round:
            continue
        h.outcome, finding, state = _judge(db, run, s, e)
        h.finding_id = finding.id if finding else None
        changed = True
        if state:
            _remember(db, run, h, state)
    db.flush()
    if changed and measure:
        _measure(db, run, mission)
    db.flush()


def _failure(e: m.ScenarioExecution) -> ScenarioResult | None:
    from ..defect_intelligence.classify import is_application_failure

    try:
        r = ScenarioResult.model_validate(e.result) if e.result else None
    except ValidationError:
        return None
    return r if r and is_application_failure(e.status, e.failure_classification, r) else None


def _judge(db: Session, run: m.TestRun, s: m.Scenario, e: m.ScenarioExecution | None) -> tuple[str, m.Finding | None, str | None]:
    """(outcome, finding, what memory keeps). Memory keeps nothing about an idea that never ran."""
    from ..defect_intelligence.classify import failed_assertions, scenario_finding_key

    if e is None or e.job_id is None or e.status not in (*VERDICT, R.BLOCKED):
        return "not_run", None, None
    if e.status == R.PASSED:
        return "held", None, "held"
    first = _failure(e)
    if e.status == R.BLOCKED or first is None:
        return "blocked", None, "blocked"
    E, F = m.ScenarioExecution, m.Finding
    repeats = [_failure(x) for x in db.scalars(select(E).where(
        E.run_id == run.id, E.scenario_version_id == e.scenario_version_id, E.purpose == "reproduce", E.status.in_(VERDICT)))]
    def failed(r: ScenarioResult) -> set[tuple[int, str]]:
        return {(a.step_index, a.assertion.kind) for a in failed_assertions(r)}

    twice = any(r is not None and failed(r) & failed(first) for r in repeats)
    key = scenario_finding_key(s.key, first) if twice or not repeats else f"flaky:{s.key}"
    finding = db.scalar(select(F).where(F.project_id == run.project_id, F.key == key[:400], F.last_run_id == run.id))
    if not twice:
        return "open", finding, "unstable" if repeats else "suspicious"
    if finding and (finding.verification or {}).get("verdict") == "rejected":  # the test was wrong, not the application
        return "blocked", finding, "blocked"
    return "refuted", finding, "refuted"


def _remember(db: Session, run: m.TestRun, h: m.MissionHypothesis, state: str) -> None:
    """`times` counts runs, so that repeating this changes nothing."""
    M = m.ExplorationMemory
    if not h.subject:
        return
    where = (M.project_id == run.project_id, M.subject == h.subject, M.technique == h.technique)
    db.execute(insert(M).values(id=new_id("mem"), organization_id=run.organization_id, project_id=run.project_id, subject=h.subject,
                                technique=h.technique, times=0, last_outcome="", created_at=m.now(), updated_at=m.now())
               .on_conflict_do_nothing(index_elements=["project_id", "subject", "technique"]))
    row = db.scalar(select(M).where(*where).with_for_update())
    if row.last_run_id != run.id:
        row.times += 1
    row.last_outcome, row.last_run_id, row.commit_sha = state, run.id, run.commit_sha


def _measure(db: Session, run: m.TestRun, mission: m.Mission) -> None:
    from ..business_rules.service import usable
    from . import coverage

    bundle = _latest_bundle(db, run)
    if bundle is None:
        return
    facts = Facts(bundle)
    ran = [(spec, e.result) for _, _, spec, e in _earlier(db, run, mission) if e is not None and e.status in VERDICT]
    rules = {r.key: r.statement for r in usable(db, run.project_id)}
    outcomes = Counter(h.outcome for h in _hypotheses(db, mission))
    mission.summary = {**mission.summary, "coverage": coverage.measure(facts, main_workflows(facts), rules, ran), "outcomes": dict(outcomes)}


def close(db: Session, run: m.TestRun, status: str) -> None:
    """The run has ended, for whatever reason."""
    mission = db.scalar(select(m.Mission).where(m.Mission.run_id == run.id))
    if mission is None or mission.status == "finished":
        return
    tried = {id_ for id_ in db.scalars(select(m.ScenarioExecution.scenario_id).where(
        m.ScenarioExecution.run_id == run.id, m.ScenarioExecution.job_id.is_not(None),
        m.ScenarioExecution.status.in_([*VERDICT, R.BLOCKED])))}
    for h in _hypotheses(db, mission):
        if h.outcome == "open" and (h.scenario_id is None or h.scenario_id not in tried):
            h.outcome = "not_run"
            if h.round == 0:
                h.basis += " The mission ended before it could be tried."
    db.flush()
    mission.summary = {**mission.summary, "outcomes": dict(Counter(h.outcome for h in _hypotheses(db, mission)))}
    if mission.status != "stopped":
        mission.status = "stopped" if status == RunStatus.CANCELLED else "finished"
    if not mission.stop_reason:
        mission.stop_reason = ("The run was cancelled." if status == RunStatus.CANCELLED else
                               f"The run ended early. {run.status_detail}".strip() if status == RunStatus.FAILED else
                               "The run ended before the next round could be chosen.")


# ---------------------------------------------------------------- for the ordinary runs
def unproven(db: Session, project_id: str) -> set[str]:
    """Scenarios of missions that no person approved and that showed no defect. They stay out of ordinary runs, which would
    otherwise grow with every mission."""
    S, F = m.Scenario, m.Finding
    with_defect = select(F.scenario_id).where(F.project_id == project_id, F.scenario_id.is_not(None), F.status != "dismissed",
                                              F.classification.not_in(["flaky_test", "unverified", "expected_behavior"]))
    return set(db.scalars(select(S.id).where(S.project_id == project_id, S.key.startswith(PREFIX, autoescape=True), S.state == "draft",
                                             S.origin != "manual", S.id.not_in(with_defect))))


def explain(h: m.MissionHypothesis, e: m.ScenarioExecution | None) -> str:
    """What an outcome means, for people."""
    detail = str((e.result or {}).get("summary") or "") if e else ""
    if h.outcome == "held":
        return "The application did what it should."
    if h.outcome == "refuted":
        return f"The application did not do this, and again when it was repeated. {detail}".strip()
    if h.outcome == "blocked":
        return f"It could not be evaluated. {detail}".strip()
    if h.outcome == "not_run":
        return detail if e and e.failure_classification == FailureClassification.POLICY_BLOCKED else "It was not tried."
    if e is None:
        return "It is waiting for a round." if h.round == 0 else "It is planned for this round."
    if e.status == R.FAILED:
        return f"It failed once and was not confirmed by a repetition, so it is not settled. {detail}".strip()
    return "It is running." if e.status not in VERDICT else "It ran and is being evaluated."
