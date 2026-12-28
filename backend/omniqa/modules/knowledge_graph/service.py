"""Application knowledge graph. Every node and edge records where it came from and how far it can be trusted, so a
runtime observation is never confused with something inferred from source."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.discovery import AnalysisBundle, DiscoveryBundle
from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import DiscoverySource as Src
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.enums import VerificationStatus as V
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import NotFound
from ...db.models import EvidenceAsset, GraphEdge, GraphNode, Repository, RepositorySnapshot, TestRun
from . import capabilities
from .paths import area, endpoint_key, match

_STATUS = [V.NEEDS_VALIDATION, V.INFERRED, V.OBSERVED, V.VERIFIED]
_CONF = [C.LOW, C.MEDIUM, C.HIGH]
_RUNTIME = {Src.UI, Src.API}


def stronger(a: str, b: str, order: list) -> str:
    if V.REJECTED in (a, b):  # a person's decision
        return V.REJECTED
    return a if order.index(a) >= order.index(b) else b


class Graph:
    """Upserts for one project. The whole graph is loaded once per ingest."""

    def __init__(self, db: Session, org_id: str, project_id: str, *, commit: str | None = None,
                 version: str | None = None, evidence_id: str | None = None):
        self.db, self.org_id, self.project_id = db, org_id, project_id
        self.commit, self.version, self.evidence_id = commit, version, evidence_id
        self.now = datetime.now(UTC)
        self.nodes = {(n.kind, n.key): n for n in db.scalars(select(GraphNode).where(GraphNode.project_id == project_id))}
        self.edges = {(e.from_id, e.to_id, e.kind): e
                      for e in db.scalars(select(GraphEdge).where(GraphEdge.project_id == project_id))}

    def of(self, kind: str) -> list[GraphNode]:
        return [n for (k, _), n in self.nodes.items() if k == kind]

    def _provenance(self, row: Any, origin: str, confidence: str, status: str) -> None:
        if row.origin not in _RUNTIME and origin in _RUNTIME:
            row.origin = origin
        row.confidence = stronger(row.confidence, confidence, _CONF)
        row.status = stronger(row.status, status, _STATUS)
        row.commit_sha = self.commit or row.commit_sha
        row.application_version = self.version or row.application_version
        row.evidence_id = self.evidence_id or row.evidence_id
        row.last_observed_at = self.now

    def node(self, kind: str, key: str, label: str, origin: str, confidence: str, status: str, /, **data: Any) -> GraphNode:
        """The names are positional so that `data` may use them too: a page has an HTTP `status`."""
        key = key[:500]
        row = self.nodes.get((kind, key))
        if row is None:
            row = GraphNode(organization_id=self.org_id, project_id=self.project_id, kind=kind, key=key,
                            label=label[:300], origin=origin, confidence=confidence, status=status, data={})
            self.db.add(row)
            self.db.flush([row])
            self.nodes[kind, key] = row
        origins = sorted({*row.data.get("origins", []), str(origin)})
        row.data = {**row.data, **{k: v for k, v in data.items() if v not in (None, "", [])}, "origins": origins}
        self._provenance(row, origin, confidence, status)
        return row

    def edge(self, a: GraphNode, b: GraphNode, kind: str, origin: str, confidence: str, status: str) -> None:
        if a.id == b.id:
            return
        row = self.edges.get((a.id, b.id, kind))
        if row is None:
            row = GraphEdge(organization_id=self.org_id, project_id=self.project_id, from_id=a.id, to_id=b.id, kind=kind,
                            origin=origin, confidence=confidence, status=status)
            self.db.add(row)
            self.edges[a.id, b.id, kind] = row
        self._provenance(row, origin, confidence, status)

    def link_endpoints(self) -> None:
        """Join endpoints seen at runtime or in a spec to the source routes that serve them."""
        routes = [n for n in self.of("endpoint") if n.data.get("source_path")]
        for n in self.of("endpoint"):
            if n.data.get("source_path"):
                continue
            method, path = n.key.split(" ", 1)
            candidates = {r.key.split(" ", 1)[1]: r for r in routes if r.key.split(" ", 1)[0] in (method, "ANY")}
            found = match(path, candidates)
            if found:
                self.edge(n, candidates[found[0]], "served_by", Src.SOURCE, C.HIGH if found[1] else C.LOW, V.INFERRED)


def _features(g: Graph) -> Any:
    from ..features.service import FeatureInventory

    return FeatureInventory(g)


def record_endpoints(db: Session, org_id: str, project_id: str, keys: set[str]) -> None:
    """Endpoints that a person's file names, as `GET /items/{}`. Nobody saw them work yet."""
    g = Graph(db, org_id, project_id)
    inv = _features(g)
    how = (Src.USER, C.MEDIUM, V.NEEDS_VALIDATION)
    for key in sorted(keys):
        method, path = key.split(" ", 1)
        offer = capabilities.of_endpoint(method, path)
        owner = inv.capability(offer, source=Src.USER, roles=[]) if offer else inv.observe(*area(path), source=Src.USER, roles=[])
        g.edge(owner, g.node("endpoint", key, key, *how), "includes", *how)
    g.link_endpoints()
    db.flush()


def ingest_discovery(db: Session, run_id: str, bundle: DiscoveryBundle) -> None:
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    evidence_id = db.scalar(select(EvidenceAsset.id).where(
        EvidenceAsset.run_id == run_id, EvidenceAsset.type == EvidenceType.DISCOVERY_BUNDLE,
    ).order_by(EvidenceAsset.id.desc()).limit(1))
    g = Graph(db, run.organization_id, run.project_id, commit=run.commit_sha, version=run.application_version,
              evidence_id=evidence_id)
    seen = (Src.UI, C.HIGH, V.OBSERVED)
    inv = _features(g)

    pages: dict[str, GraphNode] = {}
    shown_in = defaultdict(set)
    for p in bundle.pages:
        for c in p.controls:
            if c.kind != "link":
                shown_in[c.kind, c.name].add(area(p.route)[0])
    everywhere = {k for k, areas in shown_in.items() if len(areas) > 2}  # a header button belongs to no single area
    for p in bundle.pages:
        node = pages[p.key] = g.node(
            "page", p.key, p.title or p.heading or p.route, *seen, route=p.route, url=p.url, heading=p.heading,
            status=p.status, roles=sorted({*p.roles}), controls=len(p.controls),
            explored=sum(c.explored for c in p.controls), screenshot_evidence_id=p.screenshot_evidence_id)
        f = inv.observe(*area(p.route), source=Src.UI, roles=p.roles)
        g.edge(f, node, "includes", *seen)
        for role in p.roles:
            g.edge(g.node("role", role, role, *seen), node, "can_access", *seen)
        for form in p.forms:
            fn = g.node("form", f"{p.key}#{form.key}", form.name or f"{form.purpose} form", *seen, purpose=form.purpose,
                        fields=[c.field_name or c.name for c in form.fields])
            g.edge(node, fn, "has_form", *seen)
            if offer := capabilities.of_form(form, p.route):
                g.edge(inv.capability(offer, source=Src.UI, roles=p.roles), fn, "includes", *seen)
        offers = {capabilities.of_endpoint("GET", p.route)} | {
            capabilities.of_control(c, p.route) for c in p.controls if (c.kind, c.name) not in everywhere}
        for offer in sorted(filter(None, offers)):
            g.edge(inv.capability(offer, source=Src.UI, roles=p.roles), node, "includes", *seen)
    for t in bundle.transitions:
        if t.from_key in pages and t.to_key in pages:
            g.edge(pages[t.from_key], pages[t.to_key], "navigates_to", *seen)

    for r in bundle.requests:
        if r.resource_type in ("image", "stylesheet", "script", "font", "media", "manifest"):
            continue
        e = g.node("endpoint", endpoint_key(r.method, r.route), endpoint_key(r.method, r.route), Src.API, C.HIGH,
                   V.OBSERVED, status=r.status, observed=True)
        if r.page_key in pages:
            g.edge(pages[r.page_key], e, "calls", Src.API, C.HIGH, V.OBSERVED)
        if r.resource_type in ("xhr", "fetch"):
            g.edge(inv.observe(*area(r.route), source=Src.API, roles=[r.role]), e, "includes", Src.API, C.HIGH, V.OBSERVED)
        if (offer := capabilities.of_endpoint(r.method, r.route)) and (r.status or 0) not in (404, 405):
            g.edge(inv.capability(offer, source=Src.API, roles=[r.role]), e, "includes", Src.API, C.HIGH, V.OBSERVED)

    for path, item in ((bundle.openapi or {}).get("paths") or {}).items():
        for method in item if isinstance(item, dict) else ():
            if method.lower() not in ("get", "post", "put", "patch", "delete"):
                continue
            e = g.node("endpoint", endpoint_key(method, path), endpoint_key(method, path), Src.SPEC, C.MEDIUM,
                       V.NEEDS_VALIDATION, spec_path=path)
            g.edge(inv.observe(*area(path), source=Src.SPEC, roles=[]), e, "includes", Src.SPEC, C.MEDIUM, V.INFERRED)
            if offer := capabilities.of_endpoint(method, path):
                g.edge(inv.capability(offer, source=Src.SPEC, roles=[]), e, "includes", Src.SPEC, C.MEDIUM, V.INFERRED)

    if bundle.graphql_url:
        path = urlsplit(bundle.graphql_url).path
        key, how = endpoint_key("POST", path), (Src.API, C.HIGH, V.OBSERVED)
        endpoint, home = g.node("endpoint", key, key, *how, observed=True), inv.observe("area.graphql", "GraphQL", source=Src.API, roles=[])
        g.edge(home, endpoint, "includes", *how)
        from ..scenarios.graphql import Schema

        for kind, op in Schema(bundle.graphql or {}).operations():
            n = g.node("graphql_operation", f"{kind} {op['name']}", op["name"], Src.SPEC, C.HIGH, V.NEEDS_VALIDATION,
                       operation=kind, arguments=[a["name"] for a in op.get("args") or []])
            offer = capabilities.of_graphql(kind, op["name"])
            owner = inv.capability(offer, source=Src.SPEC, roles=[]) if offer else home
            g.edge(owner, n, "includes", Src.SPEC, C.HIGH, V.INFERRED)
            g.edge(n, endpoint, "served_by", Src.SPEC, C.HIGH, V.INFERRED)

    g.link_endpoints()
    run.summary = {**run.summary, "discovery": {
        **bundle.coverage.model_dump(), "pages": len({p.route for p in bundle.pages}),
        "forms": sum(len(p.forms) for p in bundle.pages), "login_ok": bundle.login_ok,
        "external_origins": bundle.external_origins[:50]}}
    db.flush()
    from ..business_rules.service import ingest_discovery_rules

    ingest_discovery_rules(db, run_id, bundle)


def ingest_analysis(db: Session, run_id: str | None, snapshot_id: str, bundle: AnalysisBundle) -> None:
    snap = db.get(RepositorySnapshot, snapshot_id)
    repo = db.get(Repository, snap.repository_id) if snap else None
    if snap is None or repo is None:
        raise NotFound("Repository snapshot not found")
    g = Graph(db, snap.organization_id, repo.project_id, commit=bundle.commit_sha or snap.commit_sha,
              evidence_id=snap.bundle_evidence_id)
    inferred = (Src.SOURCE, C.MEDIUM, V.INFERRED)
    inv = _features(g)
    symbols = {s.id: s for s in bundle.symbols}
    by_name: dict[str, list[str]] = defaultdict(list)
    for s in bundle.symbols:
        by_name[s.name].append(s.id)
    models = {m.name: m for m in bundle.models}

    def model_node(name: str) -> GraphNode:
        m = models[name]
        return g.node("model", f"{m.ref.path}::{name}", name, *inferred, table=m.table, path=m.ref.path,
                      line=m.ref.line_start, fields=[f.get("name") for f in m.fields if f.get("name")])

    def symbol_node(sid: str, kind: str) -> GraphNode:
        s = symbols[sid]
        return g.node(kind, sid, s.name, *inferred, path=s.ref.path, line=s.ref.line_start, line_end=s.ref.line_end,
                      symbol_kind=s.kind)

    def resolve(call: str, path: str) -> list[str]:
        if call in symbols:
            return [call]
        hits = by_name.get(call.rsplit(".", 1)[-1], [])
        local = [h for h in hits if symbols[h].ref.path == path]
        # A name with several definitions elsewhere is ambiguous: leave the edge out instead of guessing.
        return local[:1] or (hits if len(hits) == 1 else [])

    visited: set[str] = set()

    def expand(sid: str, node: GraphNode, depth: int) -> None:
        if sid in visited or depth > 4:
            return
        visited.add(sid)
        for call in symbols[sid].calls:
            tail = [p for p in call.replace("::", ".").split(".") if p in models]
            if tail:
                g.edge(node, model_node(tail[0]), "uses", *inferred)
            for target in resolve(call, symbols[sid].ref.path):
                if target != sid and symbols[target].name not in models:
                    child = symbol_node(target, "handler" if ("handler", target) in g.nodes else "symbol")
                    g.edge(node, child, "calls", *inferred)
                    expand(target, child, depth + 1)

    route_nodes: dict[str, GraphNode] = {}
    for r in bundle.routes:
        f = inv.observe(*area(r.path), source=Src.SOURCE, roles=[])
        if r.kind == "frontend":
            n = g.node("ui_route", r.path, r.path, *inferred, path=r.ref.path, line=r.ref.line_start, auth=r.auth)
        else:
            key = endpoint_key(r.method, r.path)
            n = route_nodes[key] = g.node("endpoint", key, key, *inferred, source_path=r.path, path=r.ref.path,
                                          line=r.ref.line_start, framework=r.framework, handler=r.handler)
            n.data = {**n.data, "auth": r.auth}  # an empty list is information here
        g.edge(f, n, "includes", *inferred)
        if offer := capabilities.of_endpoint("GET" if r.kind == "frontend" else r.method or "GET", r.path):
            g.edge(inv.capability(offer, source=Src.SOURCE, roles=[]), n, "includes", *inferred)
        if r.handler in symbols:
            h = symbol_node(r.handler, "handler")
            g.edge(n, h, "handled_by", *inferred)
            expand(r.handler, h, 0)

    for t in bundle.tests:
        n = g.node("test", f"{t.ref.path}::{t.name}", t.name, *inferred, path=t.ref.path, line=t.ref.line_start, test_kind=t.kind)
        for c in t.covers:
            targets = [g.nodes[k, c] for k in ("handler", "symbol") if (k, c) in g.nodes]
            verb, _, path = c.rpartition(" ")
            if not targets and path.startswith("/"):
                found = match(path, [k.split(" ", 1)[1] for k in route_nodes])
                targets = [x for k, x in route_nodes.items() if found and k.split(" ", 1)[1] == found[0]
                           and (not verb or k.split(" ", 1)[0] in (verb, "ANY"))]
            for x in targets:
                g.edge(n, x, "covers", *inferred)

    g.link_endpoints()
    snap.summary = {**snap.summary, "languages": bundle.languages, "frameworks": bundle.frameworks,
                    "files": len(bundle.files), "routes": len(bundle.routes), "models": len(bundle.models),
                    "tests": len(bundle.tests), "dependencies": len(bundle.dependencies),
                    "static_issues": len(bundle.static_issues), "unresolved": bundle.unresolved[:200]}
    db.flush()
    from ..business_rules.service import ingest_source_rules

    ingest_source_rules(db, project_id=repo.project_id, snapshot_id=snapshot_id, bundle=bundle)


def add_scenario(db: Session, *, org_id: str, project_id: str, scenario_id: str, key: str, title: str, feature_key: str) -> None:
    """Attach one scenario to its feature without loading the graph."""
    feature = db.scalar(select(GraphNode).where(
        GraphNode.project_id == project_id, GraphNode.kind == "feature", GraphNode.key == feature_key))
    if feature is None:
        return
    node = db.scalar(select(GraphNode).where(
        GraphNode.project_id == project_id, GraphNode.kind == "scenario", GraphNode.key == scenario_id))
    if node is None:
        node = GraphNode(organization_id=org_id, project_id=project_id, kind="scenario", key=scenario_id, label=title[:300],
                         origin=Src.USER, confidence=C.HIGH, status=V.INFERRED, data={"scenario_key": key})
        db.add(node)
        db.flush()
        db.add(GraphEdge(organization_id=org_id, project_id=project_id, from_id=node.id, to_id=feature.id, kind="tests",
                         origin=Src.USER, confidence=C.HIGH, status=V.INFERRED))


def latest_bundle(db: Session, project_id: str) -> tuple[RepositorySnapshot, AnalysisBundle] | None:
    """The newest repository analysis of a project."""
    snap = db.scalar(select(RepositorySnapshot).join(Repository, Repository.id == RepositorySnapshot.repository_id).where(
        Repository.project_id == project_id, RepositorySnapshot.bundle_evidence_id.is_not(None),
    ).order_by(RepositorySnapshot.id.desc()).limit(1))
    if snap is None:
        return None
    from ..evidence.service import read_bytes

    return snap, AnalysisBundle.model_validate_json(read_bytes(db, snap.bundle_evidence_id))
