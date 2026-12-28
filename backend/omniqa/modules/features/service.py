"""Feature inventory. A feature seen only in source or in a spec stays `needs_validation` until it is seen running."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import DiscoverySource as Src
from omniqa_contracts.enums import ExecutionResultStatus as R
from omniqa_contracts.enums import VerificationStatus as V
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.errors import Conflict
from ...db.models import Feature, GraphEdge, GraphNode, Scenario, ScenarioExecution, TestRun
from .paths_risk import risk_of

if TYPE_CHECKING:
    from ..knowledge_graph.capabilities import Capability
    from ..knowledge_graph.service import Graph


class FeatureInventory:
    def __init__(self, graph: "Graph"):
        self.g = graph
        self.rows = {f.key: f for f in graph.db.scalars(select(Feature).where(Feature.project_id == graph.project_id))}
        self.by_id = {f.id: f for f in self.rows.values()}

    def _resolve(self, f: Feature) -> Feature:
        seen = set()
        while f.merged_into_id and f.merged_into_id in self.by_id and f.id not in seen:
            seen.add(f.id)
            f = self.by_id[f.merged_into_id]
        return f

    def capability(self, c: "Capability", *, source: str, roles: list[str]) -> GraphNode:
        """Something people can do in an area. The area is recorded too, as its parent."""
        area = self.observe(*c.parent, source=source, roles=roles) if c.parent else None
        node = self.observe(c.key, c.name, source=source, roles=roles)
        child = self.by_id[node.data["feature_id"]]
        parent = self.by_id[area.data["feature_id"]] if area else None
        if parent is not None and parent is not child and parent.parent_id != child.id:
            if child.key == c.key:  # not when a person merged it into something else
                child.parent_id = child.parent_id or parent.id
            self.g.edge(area, node, "includes", source, C.HIGH if source == Src.UI else C.MEDIUM,
                        V.OBSERVED if source in (Src.UI, Src.API) else V.INFERRED)
        return node

    def observe(self, key: str, name: str, *, source: str, roles: list[str]) -> GraphNode:
        """Record that a source knows this feature, and return its graph node."""
        f = self.rows.get(key)
        if f is None:
            f = Feature(organization_id=self.g.org_id, project_id=self.g.project_id, key=key, name=name[:200], sources=[],
                        roles=[], confidence=C.MEDIUM, status=V.NEEDS_VALIDATION, risk=risk_of(key))
            self.g.db.add(f)
            self.g.db.flush([f])
            self.rows[key] = self.by_id[f.id] = f
        f = self._resolve(f)
        f.sources = sorted({*f.sources, str(source)})
        f.roles = sorted({*f.roles, *roles})
        if source == Src.UI:
            f.confidence = C.HIGH
            if f.status == V.NEEDS_VALIDATION:
                f.status = V.OBSERVED
            f.last_observed_at = self.g.now
        return self.g.node("feature", f.key, f.name, source, f.confidence, f.status, feature_id=f.id)


def merge(db: Session, feature: Feature, target: Feature) -> None:
    if feature.id == target.id or feature.project_id != target.project_id:
        raise Conflict("Choose a different feature of the same project")
    if target.review == "merged":
        raise Conflict("That feature was itself merged. Choose the feature it was merged into.")
    feature.review, feature.merged_into_id = "merged", target.id
    target.sources = sorted({*target.sources, *feature.sources})
    target.roles = sorted({*target.roles, *feature.roles})
    if Src.UI in feature.sources and target.status == V.NEEDS_VALIDATION:
        target.status, target.confidence = V.OBSERVED, C.HIGH
    # Features merged earlier into this one follow it.
    for f in db.scalars(select(Feature).where(Feature.merged_into_id == feature.id)):
        f.merged_into_id = target.id
    if target.parent_id == feature.id:
        target.parent_id = feature.parent_id
    for f in db.scalars(select(Feature).where(Feature.parent_id == feature.id, Feature.id != target.id)):
        f.parent_id = target.parent_id or target.id  # two levels only: an area and what it offers
    for s in db.scalars(select(Scenario).where(Scenario.feature_id == feature.id)):
        s.feature_id = target.id
    nodes = {n.key: n for n in db.scalars(select(GraphNode).where(
        GraphNode.project_id == feature.project_id, GraphNode.kind == "feature", GraphNode.key.in_([feature.key, target.key])))}
    old, new = nodes.get(feature.key), nodes.get(target.key)
    if not old or not new:
        return
    old.status = V.REJECTED
    taken = {(e.from_id, e.to_id, e.kind) for e in db.scalars(select(GraphEdge).where(
        (GraphEdge.from_id == new.id) | (GraphEdge.to_id == new.id)))}
    for e in list(db.scalars(select(GraphEdge).where((GraphEdge.from_id == old.id) | (GraphEdge.to_id == old.id)))):
        a, b = (new.id if x == old.id else x for x in (e.from_id, e.to_id))
        if a == b or (a, b, e.kind) in taken:
            db.delete(e)
        else:
            e.from_id, e.to_id = a, b
            taken.add((a, b, e.kind))


def mark_verified(db: Session, feature_ids: set[str]) -> None:
    """A feature counts as verified once one of its scenarios has passed."""
    if not feature_ids:
        return
    now = datetime.now(UTC)
    for f in db.scalars(select(Feature).where(Feature.id.in_(feature_ids), Feature.status != V.REJECTED)):
        f.status, f.last_observed_at = V.VERIFIED, now


def coverage(db: Session, project_id: str) -> dict[str, Any]:
    """Four separate measurements. They are never combined into one number."""
    active = [f for f in db.scalars(select(Feature).where(Feature.project_id == project_id))
              if f.review not in ("excluded", "merged")]
    ids = {f.id for f in active}
    scenario_features = {fid for fid in db.scalars(select(Scenario.feature_id).where(
        Scenario.project_id == project_id, Scenario.state.not_in(["archived", "disabled"])).distinct()) if fid in ids}
    ran = select(Scenario.feature_id).join(ScenarioExecution, ScenarioExecution.scenario_id == Scenario.id).where(
        Scenario.project_id == project_id, ScenarioExecution.status.in_([R.PASSED, R.FAILED])).distinct()
    executed = {fid for fid in db.scalars(ran) if fid in ids}
    # An area counts as covered when something in it is.
    for found in (scenario_features, executed):
        found |= {f.parent_id for f in active if f.id in found and f.parent_id in ids}

    total = db.scalar(select(func.count()).select_from(Scenario).where(
        Scenario.project_id == project_id, Scenario.state.not_in(["archived", "disabled"]))) or 0
    run_scenarios = db.scalar(select(func.count(func.distinct(ScenarioExecution.scenario_id))).join(
        Scenario, Scenario.id == ScenarioExecution.scenario_id).where(
        Scenario.project_id == project_id, Scenario.state.not_in(["archived", "disabled"]),
        ScenarioExecution.status.in_([R.PASSED, R.FAILED]))) or 0

    endpoints = list(db.scalars(select(GraphNode).where(GraphNode.project_id == project_id, GraphNode.kind == "endpoint")))
    routes = {n.id for n in endpoints if n.data.get("source_path")}
    seen = {n.id for n in endpoints if n.data.get("observed")}
    served = {e.to_id for e in db.scalars(select(GraphEdge).where(
        GraphEdge.project_id == project_id, GraphEdge.kind == "served_by")) if e.from_id in seen}
    last = db.scalar(select(TestRun).where(TestRun.project_id == project_id, TestRun.summary.has_key("discovery"))
                     .order_by(TestRun.id.desc()).limit(1))
    d = last.summary["discovery"] if last else {}
    return {
        "features": {"total": len(active), "seen_running": sum(Src.UI in f.sources or Src.API in f.sources for f in active),
                     "with_scenarios": len(scenario_features), "exercised": len(executed)},
        "scenarios": {"total": total, "executed": run_scenarios},
        "controls": {"discovered": d.get("controls_discovered", 0), "explored": d.get("controls_explored", 0)},
        "source_routes": {"total": len(routes), "seen_running": len(routes & (served | seen))},
        "last_discovery_at": last.created_at if last else None,
        "stop_reason": d.get("stop_reason", ""),
        "not_exercised": [{"id": f.id, "name": f.name, "status": f.status} for f in active if f.id not in executed],
    }
