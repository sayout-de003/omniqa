"""Comparison with the previous run, and selection of the scenarios that a code change can affect."""

from collections import defaultdict

from omniqa_contracts.enums import ExecutionResultStatus as R
from omniqa_contracts.enums import RunStatus
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import NotFound
from ...db.models import Feature, GraphEdge, GraphNode, RegressionResult, Scenario, ScenarioExecution, TestRun

_VERDICT = (R.PASSED, R.FAILED)
# Edges from a node to what it depends on. Walking them backwards leads from changed code to affected features.
_DEPENDS = ("includes", "calls", "handled_by", "uses", "served_by", "has_form")
_NO_EFFECT = (".md", ".rst", ".txt", ".png", ".jpg", ".svg", "LICENSE", ".gitignore")


def _results(db: Session, run_id: str) -> dict[str, str]:
    rows = db.execute(select(ScenarioExecution.scenario_id, ScenarioExecution.status).where(
        ScenarioExecution.run_id == run_id, ScenarioExecution.purpose == "test", ScenarioExecution.status.in_(_VERDICT)))
    return {sid: status for sid, status in rows}


def compare(db: Session, run_id: str) -> RegressionResult | None:
    """None when there is no earlier run to compare with. Blocked scenarios are in neither list."""
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    now = _results(db, run_id)
    earlier = db.scalars(select(TestRun).where(
        TestRun.project_id == run.project_id, TestRun.environment_id == run.environment_id, TestRun.id < run.id,
        TestRun.status.in_([RunStatus.COMPLETED, RunStatus.PARTIAL]), TestRun.kind.not_in(["discovery", "verify", "mission"]),
    ).order_by(TestRun.id.desc()).limit(20))
    baseline, before = None, {}
    for r in earlier:
        before = _results(db, r.id)
        if before.keys() & now.keys():
            baseline = r
            break
    if baseline is None:
        return None
    row = db.scalar(select(RegressionResult).where(RegressionResult.run_id == run_id))
    if row is None:
        row = RegressionResult(organization_id=run.organization_id, run_id=run_id)
        db.add(row)
    both = sorted(before.keys() & now.keys())
    row.baseline_run_id = baseline.id
    row.newly_failing = [s for s in both if before[s] == R.PASSED and now[s] == R.FAILED]
    row.newly_passing = [s for s in both if before[s] == R.FAILED and now[s] == R.PASSED]
    row.still_failing = [s for s in both if before[s] == now[s] == R.FAILED]
    db.flush()
    return row


def _importers(db: Session, project_id: str, files: set[str]) -> set[str]:
    from ..knowledge_graph.service import latest_bundle

    found = latest_bundle(db, project_id)
    users = defaultdict(set)
    for importer, imported in found[1].imports if found else ():
        users[imported].add(importer)
    # Direct importers only: a transitive closure over a shared helper selects everything.
    return files | {u for f in files for u in users[f]}


def select_scenarios(db: Session, project_id: str, changed_files: list[str]) -> list[str]:
    """Scenario ids affected by the changed files. When a changed code file is unknown to the graph, its effect is
    unknown too, so all scenarios are returned."""
    active = list(db.scalars(select(Scenario).where(Scenario.project_id == project_id, Scenario.state.not_in(["archived", "disabled"]))))
    code = {f for f in changed_files if not f.endswith(_NO_EFFECT)}
    if not code:
        return []
    keys = affected_features(db, project_id, changed_files)
    if keys is None:
        return sorted(s.id for s in active)
    if any(k.startswith("auth.") for k in keys):  # a session change can break anything that needs a signed-in user
        extra = {s.id for s in active if s.category in ("authorization", "session")}
    else:
        extra = set()
    features = set(db.scalars(select(Feature.id).where(Feature.project_id == project_id, Feature.key.in_(keys))))
    # Everything an affected area offers may be affected: creating a record, for example, is checked in the list.
    features |= set(db.scalars(select(Feature.id).where(Feature.parent_id.in_(features))))
    return sorted({s.id for s in active if s.feature_id in features} | extra)


def affected_features(db: Session, project_id: str, changed_files: list[str]) -> set[str] | None:
    """Keys of the features that depend on the changed files. None = the graph does not know one of them."""
    code = {f for f in changed_files if not f.endswith(_NO_EFFECT)}
    nodes = {n.id: n for n in db.scalars(select(GraphNode).where(GraphNode.project_id == project_id))}
    by_file = defaultdict(set)
    for n in nodes.values():
        if n.data.get("path"):
            by_file[n.data["path"]].add(n.id)
    start: set[str] = set()
    for f in code:
        related = {i for p in _importers(db, project_id, {f}) for i in by_file[p] if nodes[i].kind != "test"}
        if not related and not any(nodes[i].kind == "test" for i in by_file[f]):
            return None
        start |= related
    back = defaultdict(set)
    for e in db.scalars(select(GraphEdge).where(GraphEdge.project_id == project_id, GraphEdge.kind.in_(_DEPENDS))):
        back[e.to_id].add(e.from_id)
    reached, queue = set(start), list(start)
    while queue:
        for up in back[queue.pop()] - reached:
            reached.add(up)
            queue.append(up)
    return {nodes[i].key for i in reached if nodes[i].kind == "feature"}
