"""What a run's exploration mode means for this project: where to start, and which pages matter most."""

from collections import defaultdict
from collections.abc import Iterable
from typing import Any
from urllib.parse import urljoin, urlsplit

from omniqa_contracts.enums import Severity
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Invalid, NotFound
from ...db import models as m

RISK = {Severity.CRITICAL: 1.0, Severity.HIGH: 0.7, Severity.MEDIUM: 0.4, Severity.LOW: 0.2, Severity.INFO: 0.0}
MAX_PAGES = 50


def _allowed(env: m.Environment, url: str) -> bool:
    from ..environments.service import host_of

    try:
        parts = urlsplit(urljoin(env.base_url.rstrip("/") + "/", url))
    except ValueError:
        return False
    return (parts.scheme in ("http", "https") and "@" not in parts.netloc
            and parts.netloc.lower() in {*env.allowed_hosts, host_of(env.base_url)})


def check(db: Session, project_id: str, env: m.Environment, config: dict[str, Any]) -> None:
    """Refuses a configuration that exploration could not follow, before the run is created."""
    urls, features = config.get("focus_urls") or [], config.get("focus_features") or []
    mode = config.get("exploration_mode", "autonomous")
    for url in [*urls, *filter(None, [config.get("graphql_url")])]:
        if not _allowed(env, url):
            raise Invalid(f"{url[:200]} is not on an allowed host of this environment.", code="host_not_allowed")
    if features and mode != "targeted":
        raise Invalid("Features can be chosen only for targeted exploration.")
    if mode == "guided" and not urls:
        raise Invalid("Guided exploration needs at least one address in focus_urls.")
    if mode == "targeted":
        if not urls and not features:
            raise Invalid("Targeted exploration needs focus_features or focus_urls.")
        if features and not feature_pages(db, project_id, features):
            raise Invalid("These features have no known pages yet. Run a discovery first, or give focus_urls.")


def feature_pages(db: Session, project_id: str, feature_ids: Iterable[str]) -> list[tuple[str, str]]:
    """(route, url) of the pages that belong to the features. A capability without a page of its own has its area's."""
    wanted = list(dict.fromkeys(feature_ids))
    rows = list(db.scalars(select(m.Feature).where(m.Feature.project_id == project_id, m.Feature.id.in_(wanted))))
    if len(rows) != len(wanted):
        raise NotFound("Feature not found")
    pages = _pages_by_feature(db, project_id)
    children = defaultdict(list)
    for f in db.scalars(select(m.Feature).where(m.Feature.project_id == project_id, m.Feature.parent_id.in_(wanted))):
        children[f.parent_id].append(f.id)
    out: dict[str, str] = {}
    for f in rows:
        own = [p for id_ in [f.merged_into_id or f.id, *children[f.id]] for p in pages[id_]]
        for page in own or pages[f.parent_id]:
            out.setdefault(page.data["route"], page.data["url"])
    return list(out.items())[:MAX_PAGES]


def _pages_by_feature(db: Session, project_id: str) -> dict[str, list[m.GraphNode]]:
    nodes = {n.id: n for n in db.scalars(select(m.GraphNode).where(
        m.GraphNode.project_id == project_id, m.GraphNode.kind.in_(["feature", "page", "form"])))}
    edges = [e for e in db.scalars(select(m.GraphEdge).where(
        m.GraphEdge.project_id == project_id, m.GraphEdge.kind.in_(["includes", "has_form"]))) if e.from_id in nodes and e.to_id in nodes]
    page_of_form = {e.to_id: nodes[e.from_id] for e in edges if e.kind == "has_form"}
    out: dict[str, list[m.GraphNode]] = defaultdict(list)
    for e in edges:
        feature, node = nodes[e.from_id], nodes[e.to_id]
        if e.kind != "includes" or feature.kind != "feature":
            continue
        page = node if node.kind == "page" else page_of_form.get(node.id)
        if page is not None and page.data.get("url") and page.data.get("route"):
            out[feature.data.get("feature_id")].append(page)
    return out


def _past_defects(db: Session, project_id: str) -> dict[str, float]:
    """route -> weight of the worst defect ever found there. A finding that a person dismissed does not count."""
    from omniqa_contracts.enums import FindingClassification as F

    out: dict[str, float] = {}
    for f in db.scalars(select(m.Finding).where(
            m.Finding.project_id == project_id, m.Finding.page_url != "", m.Finding.status != "dismissed",
            m.Finding.classification.not_in([F.FLAKY_TEST, F.UNVERIFIED]))):
        route = worker_route(f.page_url)
        out[route] = max(out.get(route, 0.0), RISK.get(f.severity, 0.0))
    return out


def worker_route(url: str) -> str:
    """The worker writes ids as {id}; the graph writes them as {}."""
    from ..knowledge_graph.paths import normalize

    return normalize(urlsplit(url).path).replace("{}", "{id}")


def priorities(db: Session, project_id: str, mode: str, changed_files: list[str]) -> dict[str, float]:
    if mode not in ("risk", "regression", "post_deploy"):
        return {}
    if mode == "regression":
        return _past_defects(db, project_id)
    pages = _pages_by_feature(db, project_id)
    features = {f.id: f for f in db.scalars(select(m.Feature).where(m.Feature.project_id == project_id))}
    out: dict[str, float] = {}
    if mode == "risk":
        out = _past_defects(db, project_id)
        for id_, found in pages.items():
            for p in found if id_ in features else ():
                out[p.data["route"]] = max(out.get(p.data["route"], 0.0), RISK.get(features[id_].risk, 0.0))
        return out
    from ..regression.service import affected_features

    affected = affected_features(db, project_id, changed_files) if changed_files else set()
    for id_, found in pages.items():
        if affected and id_ in features and features[id_].key in affected:
            out |= {p.data["route"]: 1.0 for p in found}
    return out


def for_job(db: Session, run: m.TestRun) -> dict[str, Any]:
    """The part of DiscoverInput that depends on the run's choices."""
    cfg = run.config
    mode = cfg.get("exploration_mode", "autonomous")
    pages = feature_pages(db, run.project_id, cfg["focus_features"]) if cfg.get("focus_features") else []
    known = db.scalars(select(m.GraphNode).where(m.GraphNode.project_id == run.project_id, m.GraphNode.kind == "page")) \
        if mode == "post_deploy" else []
    return {
        "mode": mode, "focus_urls": list(dict.fromkeys([*cfg.get("focus_urls", []), *(url for _, url in pages)])),
        "focus_routes": [route for route, _ in pages], "graphql_url": cfg.get("graphql_url"),
        "priority_routes": priorities(db, run.project_id, mode, cfg.get("changed_files") or []),
        "known_routes": sorted({n.data["route"] for n in known if n.data.get("route")}),
    }
