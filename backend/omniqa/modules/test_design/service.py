"""The senior test designer: scenarios from rules and techniques, what is worth testing first, and generated API sequences."""

import hashlib
import math
from collections import Counter, defaultdict
from collections.abc import Iterable
from typing import Any

import structlog
from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.enums import Autonomy, Operation, Severity
from omniqa_contracts.outside import removes_data
from omniqa_contracts.quality import PermissionRule, StatefulResult, TransitionRule
from omniqa_contracts.scenario import HttpRequest, ScenarioSpec, http_requests
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...db import models as m
from ..environments import ownership
from ..knowledge_graph.capabilities import of_endpoint
from ..knowledge_graph.paths import area
from ..scenarios.generators import Facts, SourceRoute
from . import rules as by_rule
from . import stateful, techniques, ui
from .model import RULE, Api, Known, op_key
from .review import review, sound

__all__ = ["design", "ingest_stateful", "in_order", "plan_stateful", "priority", "review", "sound", "strategies"]

log = structlog.get_logger()
PER_FEATURE = 14
MOST = 160
SIMPLE_SHARE = 0.25  # of a limited run, for scenarios that only show that a feature works at all
_RISK = {"critical": 1.0, "high": 0.75, "medium": 0.45, "low": 0.25, "info": 0.1}


# ---------------------------------------------------------------- facts
def known_rules(rows: Iterable[m.BusinessRule]) -> list[Known]:
    from ..business_rules.service import is_binding

    out = []
    for r in rows:
        try:
            definition = RULE.validate_python(r.definition)
        except ValidationError:
            log.warning("rule_not_readable", rule=r.id)
            continue
        out.append(Known(r.key, definition, is_binding(r), r.statement))
    return out


def _may_delete(db: Session, run: m.TestRun) -> bool:
    from ..jobs.service import effective_permissions

    return effective_permissions(db.get_one(m.Environment, run.environment_id), run)[0]


def _api(facts: Facts, rules: list[Known], may_delete: bool) -> Api:
    api = Api(facts, may_delete=may_delete)
    for k in rules:
        if isinstance(k.definition, PermissionRule) and (op := api.operation(k.definition.operation)):
            api.guards[op_key(op.method, op.path)] = k.definition.roles
    return api


# ---------------------------------------------------------------- scenarios
def design(db: Session, run_id: str, bundle: DiscoveryBundle, routes: list[SourceRoute]) -> list[ScenarioSpec]:
    from ..business_rules.service import usable

    run = db.get_one(m.TestRun, run_id)
    return compose(bundle, routes, known_rules(usable(db, run.project_id)), may_delete=_may_delete(db, run))


def compose(bundle: DiscoveryBundle, routes: list[SourceRoute], rules: list[Known], may_delete: bool = True) -> list[ScenarioSpec]:
    """Pure, so that the same facts always give the same scenarios."""
    facts = Facts(bundle, routes)
    api = _api(facts, rules, may_delete)
    found = [s for k in rules for s in by_rule.of_rule(api, k)]
    found += [*techniques.of_api(api), *ui.of_pages(facts, api, rules)]
    good, dropped = sound(found)
    for key, reasons in dropped.items():
        log.info("scenario_dropped", key=key, reasons=reasons)
    return bounded(good)


def bounded(specs: list[ScenarioSpec], each: int = PER_FEATURE, most: int = MOST) -> list[ScenarioSpec]:
    """At most `each` per feature. Every technique has its turn before one of them gets a second scenario."""
    features: dict[str, dict[str, list[ScenarioSpec]]] = defaultdict(lambda: defaultdict(list))
    for s in sorted(specs, key=lambda s: (s.priority, -_RISK[s.risk], not s.rule_keys)):
        features[area_of(s)][s.technique].append(s)
    rounds: list[tuple[int, int, ScenarioSpec]] = []
    for groups in features.values():
        turns = sorted(((n, i, s) for i, group in enumerate(groups.values()) for n, s in enumerate(group)), key=lambda x: x[:2])
        rounds += [(n, place, s) for place, (n, _, s) in enumerate(turns[:each])]
    rounds.sort(key=lambda x: (x[0], x[1]))
    return [s for _, _, s in rounds[:most]]


def area_of(s: ScenarioSpec) -> str:
    """area.order.create and area.order.cancel share one budget."""
    return ".".join((s.feature_key or "home").split(".")[:2])


# ---------------------------------------------------------------- what comes first
def priority(db: Session, project_id: str) -> dict[str, float]:
    """feature id -> risk x uncertainty x impact x novelty / cost, scaled to 0..1."""
    features = list(db.scalars(select(m.Feature).where(m.Feature.project_id == project_id, m.Feature.review.not_in(["excluded", "merged"]))))
    if not features:
        return {}
    S, E, F, B = m.Scenario, m.ScenarioExecution, m.Finding, m.BusinessRule
    scenarios: dict[str, set[str]] = defaultdict(set)
    for id_, feature in db.execute(select(S.id, S.feature_id).where(S.project_id == project_id, S.feature_id.is_not(None), S.state.not_in(["archived", "disabled"]))):
        scenarios[feature].add(id_)
    last = select(E.scenario_id, E.status, E.flaky, E.started_at, E.finished_at).where(E.project_id == project_id, E.purpose == "test").distinct(
        E.scenario_id).order_by(E.scenario_id, E.id.desc())
    results = {r.scenario_id: r for r in db.execute(last)}
    defects = Counter(db.scalars(select(F.feature_id).where(F.project_id == project_id, F.feature_id.is_not(None), F.status.not_in(["dismissed", "verified_fixed"]))))
    untested: Counter[str] = Counter(db.scalars(select(B.feature_id).where(
        B.project_id == project_id, B.feature_id.is_not(None), B.status.not_in(["rejected", "outdated"]), B.last_result.in_(["not_tested", "blocked"]))))
    children = Counter(f.parent_id for f in features if f.parent_id)
    average = [_seconds(r) for r in results.values() if _seconds(r)]
    usual = sum(average) / len(average) if average else 0
    raw = {}
    for f in features:
        own = [results[i] for i in scenarios[f.id] if i in results]
        settled = sum(r.status == "passed" and not r.flaky for r in own)
        uncertainty = 1 - 0.8 * (settled / len(scenarios[f.id])) if scenarios[f.id] else 1.0
        uncertainty = min(1.0, uncertainty + 0.1 * untested[f.id])
        risk = min(1.0, _RISK.get(f.risk, 0.45) + 0.1 * min(defects[f.id], 3))
        impact = min(1.0, 0.5 + 0.1 * len(f.roles or []) + 0.05 * children[f.id] + (0.25 if _VALUABLE & set(_words(f.key)) else 0))
        novelty = 1.0 if not own else 1 / (1 + 0.15 * len(own))
        took = [_seconds(r) for r in own if _seconds(r)]
        cost = math.sqrt((sum(took) / len(took)) / usual) if took and usual else 1.0
        raw[f.id] = risk * uncertainty * impact * novelty / min(max(cost, 0.5), 2.0)
    top = max(raw.values())
    return {k: round(v / top, 4) if top else 0.0 for k, v in raw.items()}


_VALUABLE = {"create", "pay", "checkout", "refund", "approve", "order", "payment", "invoice", "transfer", "login", "register", "delete", "account", "booking"}


def _words(key: str) -> list[str]:
    return key.replace(".", " ").replace("-", " ").replace("/", " ").split()


def _seconds(r: Any) -> float:
    return max((r.finished_at - r.started_at).total_seconds(), 0) if r.started_at and r.finished_at else 0


def in_order(rows: list[tuple[int, str, str, str | None, bool, str]], scores: dict[str, float], limit: int) -> list[str]:
    """(priority, risk, key, feature id, simple, version id) of each scenario -> the version ids to run.

    Priority always decides first. Within it a feature with a higher score has more turns, but every feature has its first
    turn early. When not all fit, a part is kept for simple scenarios: a run that only knows edge cases and not whether the
    pages open is of little use."""
    ordered: list[tuple[tuple, bool, str]] = []
    turn: Counter[tuple[int, str]] = Counter()
    ranks = list(_RISK)
    for prio, risk, key, feature, simple, version in sorted(rows, key=lambda r: (r[0], ranks.index(r[1]), r[2])):
        group = (prio, feature or "")
        turn[group] += 1
        ordered.append(((prio, turn[group] / (0.25 + scores.get(feature or "", 0.3)), ranks.index(risk), key), simple, version))
    ordered.sort(key=lambda x: x[0])
    if len(ordered) > limit:
        reserved = [x for x in ordered if x[1]][: math.ceil(limit * SIMPLE_SHARE)]
        kept = {x[2] for x in reserved}
        rest = [x for x in ordered if x[2] not in kept][: limit - len(reserved)]
        ordered = sorted([*reserved, *rest], key=lambda x: x[0])
    return [version for _, _, version in ordered]


# ---------------------------------------------------------------- ideas of a model
def strategies(db: Session, run: m.TestRun, bundle: DiscoveryBundle, routes: list[SourceRoute]) -> list[ScenarioSpec]:
    """Asks the reasoning model about contradictions and risky features, and the small one about the others. Nothing is asked
    twice while rules, pages and operations stay the same."""
    from ...agents import runner
    from ...agents.routing import ask_once, tier
    from ..application_model.service import risk_patterns
    from ..business_rules.service import usable
    from .strategist import STRATEGIST, Toolbox

    if not runner.available():
        return []
    rows = usable(db, run.project_id)
    rules = known_rules(rows)
    facts = Facts(bundle, routes)
    api = _api(facts, rules, _may_delete(db, run))
    features = list(db.scalars(select(m.Feature).where(m.Feature.project_id == run.project_id, m.Feature.review.not_in(["excluded", "merged"]))))
    disputed = {r.feature_id for r in rows if r.conflicts}
    risky = {f.key for f in features if f.risk in ("critical", "high") or f.id in disputed}
    hard = {area_key(k) for k in risky}
    others = {area_key(f.key) for f in features} - hard
    titles = list(db.scalars(select(m.Scenario.title).where(m.Scenario.project_id == run.project_id).order_by(m.Scenario.priority, m.Scenario.key).limit(300)))
    patterns = [_plain(p) for p in risk_patterns(db, run.project_id)][:30]
    contradictions = {r.key for r in rows if r.conflicts}
    out: list[ScenarioSpec] = []
    for areas, difficult in ((hard, True), (others, False)):
        if not areas:
            continue
        box = Toolbox(api, rules, areas)
        if not box.ops and not box.context["pages"]:
            continue
        context = {**box.context, "focus": sorted(areas), "existing": titles, "risks": patterns if difficult else [],
                   "rules": [{"id": k, "statement": r.statement[:300], "certain": r.binding, "contradicted": r.key in contradictions} for k, r in box.rules.items()],
                   "state_machines": [{"rule": k, "record": r.definition.entity, "allowed": [f"{c.source} -> {c.to}" for c in r.definition.allowed][:40]}
                                      for k, r in box.rules.items() if isinstance(r.definition, TransitionRule)]}
        for part in ("pages", "existing", "operations"):
            while len(context[part]) > 5 and len(str(context)) > STRATEGIST.max_input_chars * 0.8:
                context[part] = context[part][: len(context[part]) * 3 // 4]
        reply = ask_once(db, tier(STRATEGIST, hard=difficult), context, organization_id=run.organization_id, project_id=run.project_id,
                         run_id=run.id, unhashed=("existing",))
        out += box.strategies(reply) if reply else []
    return sound(out)[0]


def area_key(feature_key: str) -> str:
    return ".".join(feature_key.split(".")[:2])


def _plain(pattern: Any) -> Any:
    return pattern.model_dump(mode="json") if hasattr(pattern, "model_dump") else {k: v for k, v in vars(pattern).items() if not k.startswith("_")} \
        if hasattr(pattern, "__dict__") else str(pattern)


# ---------------------------------------------------------------- generated API sequences
def plan_stateful(db: Session, run_id: str) -> str | None:
    """Id of the job, or None when nothing can be tested this way. The reason is kept in run.summary["logic"]."""
    from ...workflows.activities import latest_discovery
    from ..business_rules.service import usable
    from ..jobs.service import enqueue
    from ..scenarios.api_auth import api_auth

    run = db.get_one(m.TestRun, run_id)
    env, project = db.get_one(m.Environment, run.environment_id), db.get_one(m.Project, run.project_id)

    def no(reason: str) -> None:
        run.summary = {**run.summary, "logic": {"planned": False, "reason": reason}}

    if project.autonomy == Autonomy.OBSERVE:
        return no("The project is in Observe mode.")
    if not ownership.proven(env):
        return no(f"Nobody has proved that {ownership.site(env)} is yours.")
    if env.is_production:
        return no("Generated sequences never run against a production environment.")
    agent = db.get(m.WorkerAgent, env.agent_id) if env.agent_id else None
    if agent and agent.revoked_at:
        return no("The local agent was revoked.")
    if agent and agent.last_seen_at and Operation.LOGIC_STATEFUL not in agent.operations:
        return no("The local agent is too old for this. Update it.")
    bundle = latest_discovery(db, run)
    if bundle is None or not bundle.openapi or not env.base_url:
        return no("There is no API description.")
    if run.config.get("untrusted"):  # a pull request from a fork gets no accounts
        bundle = bundle.model_copy(update={"login_ok": {}})
    rules = known_rules(usable(db, run.project_id))
    api = _api(Facts(bundle, []), rules, _may_delete(db, run))
    seed = int(hashlib.sha256(run_id.encode()).hexdigest()[:8], 16)
    task, left_out = stateful.build(api, rules, base_url=env.base_url, api_auth=api_auth(bundle), seed=seed)
    if task is None:
        return no("The API description names no records that a test may create." + (f" Left out: {'; '.join(left_out[:20])}" if left_out else ""))
    task.actions = [a for a in task.actions if not _excluded(a.path, project.exclude_patterns)]
    if not any(a.method != "GET" for a in task.actions):
        return no("The project excludes the addresses that could be tested.")
    job = enqueue(db, organization_id=run.organization_id, project_id=run.project_id, run_id=run_id, environment_id=env.id,
                  operation=Operation.LOGIC_STATEFUL, input=task, idempotency_key=f"{run_id}:stateful",
                  account_roles=sorted({a.role for a in task.actions if a.role}))
    run.summary = {**run.summary, "logic": {"planned": True, "seed": seed, "actions": len(task.actions), "left_out": left_out[:50]}}
    return job.id


def _excluded(path: str, patterns: list[str]) -> bool:
    from ..knowledge_graph.paths import match

    return any(p and (p in path or match(path, [p]) == (p, True)) for p in patterns)


def ingest_stateful(db: Session, run_id: str, job_id: str) -> list[str]:
    """Stores each violation as a scenario. It becomes a finding only if the ordinary execution and its repetition fail too.
    The most important one comes first, because a run executes only some of them."""
    from ..scenarios.service import current, store_generated
    from ..test_runs.service import emit

    run, job = db.get_one(m.TestRun, run_id), db.get_one(m.TestJob, job_id)
    if job.run_id != run_id or job.operation != Operation.LOGIC_STATEFUL:
        raise ValueError("not a stateful job of this run")
    plan = {k: v for k, v in (run.summary.get("logic") or {}).items() if k in ("planned", "seed", "actions", "left_out")}
    if job.status != "completed":
        run.summary = {**run.summary, "logic": {**plan, "finished": False, "reason": (job.result or {}).get("error") or f"The job ended as {job.status}."}}
        return []
    result = StatefulResult.model_validate(job.result["output"])
    binding = {i["rule_key"] for i in job.payload["input"]["invariants"] if i["binding"]}
    asked = {i["rule_key"] for i in job.payload["input"]["invariants"]}
    specs = [_owned(v.scenario, v.rule_key, binding) for v in result.violations if v.rule_key is None or v.rule_key in asked]
    good, dropped = sound(specs)
    store_generated(db, organization_id=run.organization_id, project_id=run.project_id, specs=good)
    rows = list(db.scalars(select(m.Scenario).where(
        m.Scenario.project_id == run.project_id, m.Scenario.key.in_([s.key for s in good]),
        m.Scenario.state.not_in(["archived", "disabled"]), m.Scenario.quarantined.is_(False))))
    scores, by_key = priority(db, run.project_id), {s.key: s for s in good}

    def importance(row: m.Scenario) -> tuple:
        """A broken rule that is certain, a server error, a broken assumption. Then the feature, then the shorter sequence."""
        s = by_key[row.key]
        strength = 1 if not s.rule_keys else 0 if s.rule_keys[0] in binding else 2
        return strength, -scores.get(row.feature_id or "", 0), len(s.steps), s.key

    rows.sort(key=importance)
    versions = [current(db, s).id for s in rows]
    summary = {**plan, "finished": True, "sequences": result.sequences, "requests": result.requests, "violations": len(versions),
               "invariants_checked": result.invariants_checked, "not_evaluated": sorted(asked - set(result.invariants_checked)),
               "transitions_seen": [list(t) for t in result.transitions_seen][:200],
               "never_succeeded": sorted(k for k, n in result.actions_succeeded.items() if not n),
               "notes": [*result.notes, *[f"{k}: {' '.join(r)}" for k, r in dropped.items()]][:50]}
    if (run.summary.get("logic") or {}) != summary:
        run.summary = {**run.summary, "logic": summary}
        emit(db, run_id, "logic.stateful", f"{result.sequences} generated sequences with {result.requests} requests showed {len(versions)} problems to check.",
             {"violations": len(versions), "seed": result.seed})
    return versions


def _owned(s: ScenarioSpec, rule_key: str | None, binding: set[str]) -> ScenarioSpec:
    """A worker does not decide how strong a rule is, or which feature it belongs to."""
    s = s.model_copy(deep=True)
    for step in [*s.steps, *s.cleanup]:
        for a in step.assertions:
            if a.kind != "no_server_error" and (a.oracle == "universal" or (a.oracle == "specified" and rule_key not in binding)):
                a.oracle = "heuristic"
    sent = [x.do for x in s.steps if isinstance(x.do, HttpRequest)]
    last = next((r for r in reversed(sent) if r.method != "GET"), sent[-1] if sent else None)
    if last:
        path = "/".join("{id}" if p.startswith("{{") else p for p in last.url.split("/"))
        offer = of_endpoint(last.method, path)
        s.feature_key = offer.key if offer else area(path)[0]
    s.rule_keys = [rule_key] if rule_key else []
    s.mutates_state = True
    s.destructive = any(removes_data(r.method, r.url) for x in s.steps for r in http_requests(x.do))
    s.risk = Severity.HIGH
    if not s.key.startswith("stateful."):
        s.key = f"stateful.{s.key}"[:290]
    return s
