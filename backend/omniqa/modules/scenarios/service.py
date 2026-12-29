"""Scenario registry: generation, versions and selection for a run."""

from typing import TYPE_CHECKING, Any

from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.enums import Autonomy, EvidenceType, Operation
from omniqa_contracts.scenario import Login, ScenarioSpec, UseSession, http_requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid, NotFound
from ...db.models import (
    Environment,
    EvidenceAsset,
    Feature,
    GraphNode,
    Project,
    Scenario,
    ScenarioVersion,
    TestAccount,
    TestRun,
    TestSuite,
)
from ..environments import ownership
from ..knowledge_graph.paths import match
from .generators import Facts, SourceRoute, generate

if TYPE_CHECKING:
    from .collections import Imported

MACHINE = ("system", "llm")
DEFAULT_LIMIT = 200


def roles_used(spec: ScenarioSpec) -> list[str]:
    """Every role whose account a job for this scenario needs."""
    roles = {spec.user_role} if spec.user_role else set()
    for s in [*spec.steps, *spec.cleanup]:
        if isinstance(s.do, Login | UseSession) and s.do.role:
            roles.add(s.do.role)
        roles |= {r.auth_role for r in http_requests(s.do) if r.auth_role}
    return sorted(roles)


def operation_for(spec: ScenarioSpec) -> Operation:
    return {"browser": Operation.BROWSER_EXECUTE_SCENARIO, "api": Operation.API_EXECUTE_SCENARIO,
            "desktop": Operation.DESKTOP_EXECUTE_SCENARIO, "android": Operation.MOBILE_EXECUTE_SCENARIO,
            "ios": Operation.MOBILE_EXECUTE_SCENARIO}[spec.adapter]


def current(db: Session, scenario: Scenario) -> ScenarioVersion:
    return db.scalar(select(ScenarioVersion).where(
        ScenarioVersion.scenario_id == scenario.id, ScenarioVersion.version == scenario.current_version))


def _describe(row: Scenario, spec: ScenarioSpec) -> None:
    row.title, row.category, row.risk = spec.title[:300], spec.category, spec.risk
    row.priority, row.adapter = spec.priority, spec.adapter


def _feature_id(db: Session, project_id: str, key: str | None) -> str | None:
    if not key:
        return None
    f = db.scalar(select(Feature).where(Feature.project_id == project_id, Feature.key == key))
    if f is None and key.count(".") > 1:  # a capability that was not recorded: its area
        return _feature_id(db, project_id, key.rsplit(".", 1)[0])
    return (f.merged_into_id or f.id) if f else None


def _graph(db: Session, row: Scenario, key: str) -> None:
    from ..knowledge_graph.service import add_scenario

    f = db.get(Feature, row.feature_id) if row.feature_id else None
    if f:
        add_scenario(db, org_id=row.organization_id, project_id=row.project_id, scenario_id=row.id, key=key, title=row.title, feature_key=f.key)


def assumed(spec: ScenarioSpec) -> ScenarioSpec:
    """What an agent expects is an assumption. Only a server error is wrong whoever says so."""
    def plain(steps: list[Any]) -> list[Any]:
        return [s.model_copy(update={"assertions": [a if a.oracle == "universal" and a.kind == "no_server_error" else a.model_copy(
            update={"oracle": "heuristic"}) for a in s.assertions]}) for s in steps]

    return spec.model_copy(update={"steps": plain(spec.steps), "cleanup": plain(spec.cleanup), "rule_keys": []})


def create(db: Session, *, organization_id: str, project_id: str, spec: ScenarioSpec, origin: str, author: str,
           state: str = "draft", feature_id: str | None = None) -> Scenario:
    if db.scalar(select(Scenario.id).where(Scenario.project_id == project_id, Scenario.key == spec.key)):
        raise Conflict("A scenario with this key already exists")
    row = Scenario(organization_id=organization_id, project_id=project_id, key=spec.key, origin=origin, state=state, current_version=1,
                   feature_id=feature_id or _feature_id(db, project_id, spec.feature_key))
    _describe(row, spec)
    db.add(row)
    db.flush()
    db.add(ScenarioVersion(organization_id=organization_id, scenario_id=row.id, version=1, spec=spec.model_dump(mode="json"), author=author))
    db.flush()
    _graph(db, row, spec.key)
    return row


def add_version(db: Session, row: Scenario, spec: ScenarioSpec, author: str) -> ScenarioVersion:
    row.current_version += 1
    _describe(row, spec)
    v = ScenarioVersion(organization_id=row.organization_id, scenario_id=row.id, version=row.current_version,
                        spec=spec.model_dump(mode="json"), author=author)
    db.add(v)
    db.flush()
    return v


def store_generated(db: Session, *, organization_id: str, project_id: str, specs: list[ScenarioSpec], origin: str = "generated") -> list[str]:
    """Adds new scenarios and refreshes unreviewed ones. A scenario that a person wrote, edited, approved, disabled
    or archived is never changed."""
    author = "llm" if origin == "llm" else "system"
    rows = {s.key: s for s in db.scalars(select(Scenario).where(Scenario.project_id == project_id))}
    changed = []
    for spec in specs:
        row = rows.get(spec.key)
        if row is None:
            row = create(db, organization_id=organization_id, project_id=project_id, spec=spec, origin=origin, author=author)
            rows[spec.key] = row
        elif row.state != "draft" or row.origin == "manual":
            continue
        else:
            last = current(db, row)
            if last.author not in MACHINE or last.spec == spec.model_dump(mode="json"):
                continue
            add_version(db, row, spec, author)
            _narrow(db, row, spec)
        changed.append(row.id)
    return changed


def import_collection(db: Session, *, organization_id: str, project_id: str, document: dict[str, Any], form: str, role: str | None,
                      variables: dict[str, str]) -> tuple[list[str], "Imported"]:
    from ..environments.service import host_of
    from ..knowledge_graph.service import record_endpoints
    from .collections import read

    environments = list(db.scalars(select(Environment).where(Environment.project_id == project_id, Environment.organization_id == organization_id)))
    hosts = {h.lower(): False for e in environments for h in e.allowed_hosts} | {host_of(e.base_url): True for e in environments if e.base_url}
    if not hosts:
        raise Invalid("Add an environment first. Only requests to its hosts are imported.")
    if role and not db.scalar(select(TestAccount.id).where(TestAccount.environment_id.in_([e.id for e in environments]), TestAccount.role == role)):
        raise NotFound("There is no test account with this role")
    found = read(document, form=form, hosts=hosts, role=role, variables=variables)
    record_endpoints(db, organization_id, project_id, found.endpoints)
    ids = store_generated(db, organization_id=organization_id, project_id=project_id, specs=found.specs, origin="imported")
    return ids, found


def _narrow(db: Session, row: Scenario, spec: ScenarioSpec) -> None:
    """Moves a scenario from an area to the capability it tests. Any other assignment stays."""
    f = db.get(Feature, found) if (found := _feature_id(db, row.project_id, spec.feature_key)) else None
    if f and f.id != row.feature_id and row.feature_id in (None, f.parent_id):
        row.feature_id = f.id
        _graph(db, row, spec.key)


def _source_routes(db: Session, project_id: str) -> list[SourceRoute]:
    nodes = db.scalars(select(GraphNode).where(GraphNode.project_id == project_id, GraphNode.kind == "endpoint"))
    return [SourceRoute(n.key.split(" ", 1)[0], n.data["source_path"], n.data.get("auth") or []) for n in nodes if n.data.get("source_path")]


def generate_for_run(db: Session, run_id: str) -> list[str]:
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    asset = db.scalar(select(EvidenceAsset.id).where(
        EvidenceAsset.run_id == run_id, EvidenceAsset.type == EvidenceType.DISCOVERY_BUNDLE).order_by(EvidenceAsset.id.desc()).limit(1))
    if asset is None:
        return []
    from ..evidence.service import read_bytes

    bundle = DiscoveryBundle.model_validate_json(read_bytes(db, asset))
    if bundle.base_url.startswith("app://"):  # an app on a phone or a desktop
        from ..mobile.scenarios import generate as generate_mobile
        from ..mobile.service import platform_of
        from .desktop import generate as generate_desktop

        platform = platform_of(db, db.get(Environment, run.environment_id))
        return store_generated(db, organization_id=run.organization_id, project_id=run.project_id,
                               specs=generate_mobile(bundle, platform) if platform else generate_desktop(bundle))
    routes = _source_routes(db, run.project_id)
    from ..test_design.service import design, sound

    specs = generate(bundle, routes)
    specs += sound(design(db, run_id, bundle, routes), known=specs)[0]
    ids = store_generated(db, organization_id=run.organization_id, project_id=run.project_id, specs=specs)
    if run.config.get("use_llm", True):
        ids += _llm_additions(db, run, bundle, routes)
    return list(dict.fromkeys(ids))


def _llm_additions(db: Session, run: TestRun, bundle: DiscoveryBundle, routes: list[SourceRoute]) -> list[str]:
    from ...agents import runner
    from ...agents.contracts import SCENARIO
    from ..test_design.service import sound, strategies
    from .proposals import Inventory

    if not runner.available():
        return []
    # Workflow activities are retried; one run asks the model once.
    if (run.summary.get("llm_scenarios")) is not None:
        return []
    inventory = Inventory(Facts(bundle, routes))
    titles = list(db.scalars(select(Scenario.title).where(Scenario.project_id == run.project_id).limit(400)))
    context = {**inventory.context, "existing": titles}
    while inventory.context["pages"] and len(str(context)) > SCENARIO.max_input_chars * 0.8:
        inventory.context["pages"].pop()
        context["pages"] = inventory.context["pages"]
    reply = runner.run_agent(db, SCENARIO, context, organization_id=run.organization_id, project_id=run.project_id, run_id=run.id)
    specs, _ = sound([*(inventory.build_all(reply) if reply else []), *strategies(db, run, bundle, routes)])
    ids = store_generated(db, organization_id=run.organization_id, project_id=run.project_id, specs=specs, origin="llm")
    run.summary = {**run.summary, "llm_scenarios": len(ids)}
    return ids


def select_for_run(db: Session, run_id: str) -> list[str]:
    """Scenario version ids to execute, most important first. The reasons for leaving scenarios out are kept in
    run.summary["selection"], so that a report never presents a partial selection as the whole."""
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    env, project, cfg = db.get(Environment, run.environment_id), db.get(Project, run.project_id), run.config
    wanted: set[str] | None = None
    if cfg.get("scenario_ids"):
        wanted = set(cfg["scenario_ids"])
    elif cfg.get("suite_id"):
        suite = db.get(TestSuite, cfg["suite_id"])
        if suite is None or suite.project_id != run.project_id:
            raise NotFound("Test suite not found")
        wanted = set(suite.scenario_ids)
    elif cfg.get("changed_files"):
        from ..regression.service import select_scenarios

        wanted = set(select_scenarios(db, run.project_id, cfg["changed_files"]))

    excluded = set(db.scalars(select(Feature.id).where(Feature.project_id == run.project_id, Feature.review == "excluded")))
    excluded |= set(db.scalars(select(Feature.id).where(Feature.parent_id.in_(excluded))))
    routes = [r for r in project.exclude_patterns if r]
    from ..mobile.service import belongs_elsewhere, platform_of

    platform = platform_of(db, env)
    from ..missions.service import unproven

    ideas = set() if cfg.get("scenario_ids") or cfg.get("suite_id") else unproven(db, run.project_id)
    skipped: dict[str, int] = {}
    chosen: list[tuple[int, str, str, str | None, bool, str]] = []
    rows = db.execute(select(Scenario, ScenarioVersion).join(ScenarioVersion, (ScenarioVersion.scenario_id == Scenario.id) & (
        ScenarioVersion.version == Scenario.current_version)).where(Scenario.project_id == run.project_id))
    for s, v in rows:
        if s.state in ("archived", "disabled") or (wanted is not None and s.id not in wanted):
            continue
        if s.id in ideas:
            skipped["idea_of_a_mission"] = skipped.get("idea_of_a_mission", 0) + 1
            continue
        spec = ScenarioSpec.model_validate(v.spec)
        # A scenario that was asked for by name is kept, so that the run can say why it cannot run here.
        elsewhere = wanted is None and belongs_elsewhere(platform, env, spec)
        reason = "other_environment" if elsewhere else _blocked(run, env, project, s, spec, excluded, routes)
        if reason:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        chosen.append((s.priority, s.risk, s.key, s.feature_id, not spec.technique, v.id))
    limit = int(cfg.get("max_scenarios") or DEFAULT_LIMIT)
    if len(chosen) > limit:
        skipped["over_the_limit"] = len(chosen) - limit
    from ..test_design.service import in_order, priority

    picked = in_order(chosen, priority(db, run.project_id), limit)
    run.summary = {**run.summary, "selection": {"selected": len(picked), "skipped": skipped}}
    return picked


def _blocked(run: TestRun, env: Environment, project: Project, s: Scenario, spec: ScenarioSpec, excluded: set[str], routes: list[str]) -> str | None:
    cfg = run.config
    if s.quarantined:
        return "quarantined"
    if s.feature_id in excluded:
        return "feature_excluded"
    if cfg.get("approved_only") and s.state != "approved":
        return "not_approved"
    if cfg.get("categories") and s.category not in cfg["categories"]:
        return "other_category"
    if spec.mutates_state and ownership.autonomy(project, env) == Autonomy.OBSERVE:
        return "observe_only"
    if spec.mutates_state and env.is_production and not run.approved_by:
        return "production_needs_approval"
    from ..jobs.service import effective_permissions

    if spec.destructive and not effective_permissions(env, run)[0]:  # the same rule as when the job is sent out
        return "destructive_needs_approval"
    urls = [getattr(x.do, "url", "") for x in spec.steps if getattr(x.do, "url", "")]
    if routes and any(p in u or match(u, [p]) == (p, True) for u in urls for p in routes):
        return "excluded_path"
    return None


def serialize(s: Scenario) -> dict[str, Any]:
    return {f: getattr(s, f) for f in ("id", "project_id", "feature_id", "key", "title", "category", "risk", "priority", "adapter", "origin",
                                       "state", "quarantined", "current_version", "owner_id", "created_at", "updated_at")}
