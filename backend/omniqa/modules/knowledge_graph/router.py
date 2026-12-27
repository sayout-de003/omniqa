from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import or_, select

from ...core.context import Ctx, require
from ...db.models import GraphEdge, GraphNode, Project

router = APIRouter()


class Provenance(BaseModel):
    id: str
    kind: str
    origin: str
    confidence: str
    status: str
    commit_sha: str | None
    application_version: str | None
    evidence_id: str | None
    discovered_at: str
    last_observed_at: str | None


class NodeOut(Provenance):
    key: str
    label: str
    data: dict[str, Any]


class EdgeOut(Provenance):
    from_id: str
    to_id: str


class GraphOut(BaseModel):
    nodes: list[NodeOut]
    edges: list[EdgeOut]
    truncated: bool = False


def _base(x: GraphNode | GraphEdge) -> dict[str, Any]:
    return {**{f: getattr(x, f) for f in ("id", "kind", "origin", "confidence", "status", "commit_sha",
                                          "application_version", "evidence_id")},
            "discovered_at": x.created_at.isoformat(),
            "last_observed_at": x.last_observed_at.isoformat() if x.last_observed_at else None}


def _node(n: GraphNode) -> NodeOut:
    return NodeOut(**_base(n), key=n.key, label=n.label, data=n.data)


def _edge(e: GraphEdge) -> EdgeOut:
    return EdgeOut(**_base(e), from_id=e.from_id, to_id=e.to_id)


@router.get("/projects/{project_id}/architecture-graph")
def architecture_graph(project_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))],
                       kind: Annotated[list[str] | None, Query()] = None,
                       limit: Annotated[int, Query(ge=1, le=5000)] = 2000) -> GraphOut:
    ctx.get(Project, project_id)
    q = select(GraphNode).where(GraphNode.project_id == project_id, GraphNode.organization_id == ctx.org_id)
    if kind:
        q = q.where(GraphNode.kind.in_(kind))
    nodes = list(ctx.db.scalars(q.order_by(GraphNode.id).limit(limit + 1)))
    truncated, nodes = len(nodes) > limit, nodes[:limit]
    ids = {n.id for n in nodes}
    edges = ctx.db.scalars(select(GraphEdge).where(
        GraphEdge.project_id == project_id, GraphEdge.organization_id == ctx.org_id))
    return GraphOut(nodes=[_node(n) for n in nodes],
                    edges=[_edge(e) for e in edges if e.from_id in ids and e.to_id in ids], truncated=truncated)


@router.get("/projects/{project_id}/architecture-graph/nodes/{node_id}")
def node_neighbourhood(project_id: str, node_id: str, ctx: Annotated[Ctx, Depends(require("projects:read"))]) -> GraphOut:
    """One node, the nodes next to it and the edges between them."""
    ctx.get(Project, project_id)
    node = ctx.get(GraphNode, node_id)
    edges = list(ctx.db.scalars(select(GraphEdge).where(
        GraphEdge.project_id == project_id, or_(GraphEdge.from_id == node.id, GraphEdge.to_id == node.id)).limit(500)))
    ids = {node.id, *(e.from_id for e in edges), *(e.to_id for e in edges)}
    nodes = ctx.db.scalars(select(GraphNode).where(GraphNode.id.in_(ids)))
    return GraphOut(nodes=[_node(n) for n in nodes], edges=[_edge(e) for e in edges])
