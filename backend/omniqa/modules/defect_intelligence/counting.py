"""Which findings count, and which are one problem seen twice.

A finding that repeats another one's cause stays visible and keeps its evidence. `root_cause.same_cause_as` names the one
that counts, so that repeated evidence does not inflate a number."""

import re
from collections import defaultdict
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import EvidenceLevel, FindingClassification
from omniqa_contracts.protocol import ScenarioResult
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.orm import Session

from ...db.models import Finding, ScenarioExecution, TestRun
from ..knowledge_graph.paths import endpoint_key, normalize
from . import classify

LINK = "same_cause_as"
NO_DEFECT = (FindingClassification.IMPROVEMENT, FindingClassification.EXPECTED_BEHAVIOR)
OPEN = ("open", "triaged")
_POSSIBLE = (FindingClassification.POTENTIAL_BUG, FindingClassification.UNVERIFIED, FindingClassification.FLAKY_TEST, *NO_DEFECT)
_HAS_IDENTITY = re.compile(r"<(?:html|body)\b|\s(?:id|class|name|href|src|data-testid)=")


def counts(f: Finding) -> bool:
    return (f.verification or {}).get("verdict") != "rejected" and f.classification not in NO_DEFECT and LINK not in (f.root_cause or {})


def counted() -> ColumnElement[bool]:
    """`counts` for a query."""
    return and_(func.coalesce(Finding.verification["verdict"].astext, "") != "rejected", Finding.classification.not_in(NO_DEFECT),
                ~Finding.root_cause.has_key(LINK))


def _shared_requests(f: Finding, results: dict[str, ScenarioResult]) -> set[str]:
    """5xx answers that explain a failed scenario: a change that was not saved, or the page itself."""
    r = results.get(f.scenario_id or "")
    if r is None:
        return set()
    page = normalize(urlsplit(f.page_url).path)
    return {endpoint_key(x.get("method"), str(x.get("route") or "/")) for x in classify.server_errors(r)
            if str(x.get("method") or "GET").upper() not in ("GET", "HEAD") or normalize(str(x.get("route") or "")) == page}


def cause_keys(f: Finding, results: dict[str, ScenarioResult]) -> set[tuple[str, ...]]:
    """Two findings with a key in common have one cause. Only strong reasons are used: a wrong link would hide a defect."""
    out: set[tuple[str, ...]] = set()
    v, cause = f.verification or {}, f.root_cause or {}
    if v.get("group") and v.get("verdict") == "doubtful":
        out.add(("answer", v["group"]))
    top = next((x for x in f.source_refs if x.get("path")), None)
    if top and cause.get("text") and top.get("evidence_level") == EvidenceLevel.RUNTIME and top.get("confidence") == "high":
        out.add(("line", top["path"], str(top.get("line_start")), classify.fingerprint(cause["text"].split(" at ")[0])))
    if f.key.startswith("server_error:"):
        out.add(("request", f.key.removeprefix("server_error:")))
    out |= {("request", x) for x in _shared_requests(f, results)}
    if f.key.startswith("obs:axe_violation:"):  # the same element of a shared layout, found on every page
        element = re.search(r"for example (<[^>]*>)", f.description)
        if element and _HAS_IDENTITY.search(element[1]):
            out.add(("element", f.key.rsplit(":", 1)[-1], element[1]))
    return out


def _confirmed(f: Finding) -> bool:
    return f.classification not in _POSSIBLE


def _rank(f: Finding) -> int:
    return classify.SEVERITIES.index(f.severity)


def _plan(rows: list[Finding], results: dict[str, ScenarioResult]) -> dict[str, str]:
    """finding id -> id of the finding that stands for it."""
    parent = {f.id: f.id for f in rows}

    def root(x: str) -> str:
        while parent[x] != x:
            x = parent[x]
        return x

    first: dict[tuple[str, ...], str] = {}
    for f in rows:
        for key in sorted(cause_keys(f, results)):
            parent[root(f.id)] = root(first.setdefault(key, f.id))
    groups: dict[str, list[Finding]] = defaultdict(list)
    for f in rows:
        groups[root(f.id)].append(f)
    out = {}
    for group in groups.values():
        # The strongest stands for the others. A stronger or more certain one is never hidden behind a weaker one.
        lead = min(group, key=lambda f: (-_confirmed(f), -_rank(f), not f.key.startswith(("server_error:", "js:")), f.id))
        out |= {f.id: lead.id for f in group if f is not lead and _rank(f) <= _rank(lead)}
    return out


def link_causes(db: Session, run: TestRun) -> None:
    """Links the findings that this run saw. Safe to repeat: the links are computed again each time."""
    rows = list(db.scalars(select(Finding).where(Finding.project_id == run.project_id, Finding.last_run_id == run.id, Finding.status.in_(OPEN))
                           .order_by(Finding.id)))
    usable = [f for f in rows if (f.verification or {}).get("verdict") != "rejected" and f.classification not in (
        *NO_DEFECT, FindingClassification.FLAKY_TEST)]
    results: dict[str, ScenarioResult] = {}
    wanted = {f.scenario_id for f in usable if f.scenario_id}
    if wanted:
        for e in db.scalars(select(ScenarioExecution).where(ScenarioExecution.run_id == run.id, ScenarioExecution.scenario_id.in_(wanted),
                                                            ScenarioExecution.purpose == "test", ScenarioExecution.status == "failed")):
            if e.result:
                results[e.scenario_id] = ScenarioResult.model_validate(e.result)
    links = _plan(usable, results)
    for f in rows:
        old: dict[str, Any] = f.root_cause or {}
        if old.get(LINK) != links.get(f.id):
            f.root_cause = {k: v for k, v in old.items() if k != LINK} | ({LINK: links[f.id]} if f.id in links else {})
    db.flush()


def release(db: Session, f: Finding) -> None:
    """The finding that stood for others is closed or dismissed. The others count on their own again."""
    for other in db.scalars(select(Finding).where(Finding.project_id == f.project_id, Finding.root_cause[LINK].astext == f.id)):
        other.root_cause = {k: v for k, v in other.root_cause.items() if k != LINK}
