"""What must always hold in an application, where each rule was learned, and what people decided about it.

A person's decision outlives every analysis. When the code or the application later says something else, that claim gets a row of
its own beside the decided one, so that the difference is seen instead of settled in silence.
"""

import hashlib
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

import structlog
from omniqa_contracts.discovery import AnalysisBundle, DiscoveryBundle
from omniqa_contracts.enums import Confidence, ExecutionResultStatus, FailureClassification
from omniqa_contracts.naming import entity_name
from omniqa_contracts.quality import BINDING, PermissionRule, Provenance, Rule, SourceRule, StatementRule
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid, NotFound
from ...db.models import (
    BusinessRule,
    Feature,
    Repository,
    RepositorySnapshot,
    ScenarioExecution,
    ScenarioVersion,
    TestRun,
)
from . import definitions, observed

log = structlog.get_logger()
USER_KEY = "user:"
AGENT_KEY = "agent:"
MOST_PROPOSED = 200  # by agents and still undecided, in one project
CLOSED = ("rejected", "outdated")
_ORDER = [Provenance.USER_SPECIFIED, Provenance.SOURCE_DERIVED, Provenance.OBSERVED, Provenance.INFERRED, Provenance.UNVERIFIED]
UNREADABLE = "Business rules could not be read"  # the note of an analysis that found no rules because it failed


def decided(r: BusinessRule) -> bool:
    return r.status in ("confirmed", "rejected") or r.provenance == Provenance.USER_SPECIFIED


def is_binding(r: BusinessRule) -> bool:
    """Whether a broken rule may use the `specified` oracle. A contradiction that nobody settled makes it a hypothesis."""
    return r.provenance in BINDING and r.status not in CLOSED and not r.conflicts


def _rows(db: Session, project_id: str) -> list[BusinessRule]:
    return list(db.scalars(select(BusinessRule).where(BusinessRule.project_id == project_id).order_by(BusinessRule.id)))


class _Store:
    """The rules of one project during one ingest."""

    def __init__(self, db: Session, organization_id: str, project_id: str):
        self.db, self.organization_id, self.project_id = db, organization_id, project_id
        self.rows = {r.key: r for r in _rows(db, project_id)}
        self.features: dict[str, str] = {}
        for f in db.scalars(select(Feature).where(Feature.project_id == project_id, Feature.key.like("area.%"))):
            area = f.key.removeprefix("area.")
            if "." not in area:
                self.features[entity_name(area.rsplit("/", 1)[-1])] = f.merged_into_id or f.id
        self.seen: set[str] = set()
        self.changed: list[str] = []

    def put(self, key: str, d: Rule, statement: str, *, provenance: Provenance, confidence: str, ref: dict[str, Any], commit_sha: str | None,
            mine: Any) -> None:
        """`mine` tells whether a stored reference comes from the same place as `ref`."""
        definition, row = definitions.dump(d), self.rows.get(key)
        if row is not None and definitions.canonical(definitions.parse(row.definition)) != definitions.canonical(d) and (
                decided(row) or any(not mine(x) for x in row.source_refs)):
            key = f"{key[:285]}~{definitions.digest(d)}"
            row = self.rows.get(key)
        self.seen.add(key)
        if row is None:
            row = BusinessRule(
                organization_id=self.organization_id, project_id=self.project_id, key=key, kind=definition["type"], statement=statement,
                definition=definition, provenance=provenance, status="proposed", confidence=confidence, source_refs=[ref], commit_sha=commit_sha,
                conflicts=[], last_result="not_tested", feature_id=self.features.get(definitions.entity_of(d)))
            self.db.add(row)
            self.db.flush()
            self.rows[key] = row
            self.changed.append(row.id)
            return
        row.source_refs = [*(x for x in row.source_refs if not mine(x)), ref]
        row.commit_sha = commit_sha or row.commit_sha
        row.feature_id = row.feature_id or self.features.get(definitions.entity_of(d))
        if decided(row):
            return
        if definitions.canonical(definitions.parse(row.definition)) != definitions.canonical(d):
            row.last_result, row.last_checked_run_id = "not_tested", None  # that was another rule
            self.changed.append(row.id)
        elif row.status == "outdated":
            self.changed.append(row.id)
        row.definition, row.kind, row.statement = definition, definition["type"], statement
        row.status, row.confidence, row.provenance = "proposed", confidence, provenance

    def retire(self, mine: Any) -> None:
        """Rules that were read in this place before and are gone now."""
        for key, row in self.rows.items():
            if key in self.seen or key.startswith(USER_KEY) or not any(mine(x) for x in row.source_refs):
                continue
            left = [x for x in row.source_refs if not mine(x)]
            row.source_refs = left
            if not left and not decided(row) and row.status != "outdated":
                row.status = "outdated"
                self.changed.append(row.id)


def ingest_source_rules(db: Session, *, project_id: str, snapshot_id: str, bundle: AnalysisBundle) -> list[str]:
    """Ids of rules that are new, changed or outdated."""
    snap = db.get(RepositorySnapshot, snapshot_id)
    repo = db.get(Repository, snap.repository_id) if snap else None
    if snap is None or repo is None or repo.project_id != project_id:
        raise NotFound("Repository snapshot not found")
    if any(note.startswith(UNREADABLE) for note in bundle.unresolved):
        return []
    store = _Store(db, snap.organization_id, project_id)

    def mine(ref: dict[str, Any]) -> bool:
        return ref.get("repository_id") == repo.id

    for raw in bundle.rules:
        try:
            rule = SourceRule.model_validate(raw)
        except ValidationError:  # from a worker of another version
            log.warning("business_rule_skipped", project_id=project_id, key=str(raw.get("key"))[:200])
            continue
        store.put(rule.key[:300], rule.definition, rule.statement, provenance=Provenance.SOURCE_DERIVED, confidence=rule.confidence,
                  ref={**rule.ref.model_dump(mode="json"), "repository_id": repo.id}, commit_sha=bundle.commit_sha or snap.commit_sha, mine=mine)
    store.retire(mine)
    db.flush()
    find_conflicts(db, project_id)
    return list(dict.fromkeys(store.changed))


def ingest_discovery_rules(db: Session, run_id: str, bundle: DiscoveryBundle) -> list[str]:
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    store = _Store(db, run.organization_id, run.project_id)
    for x in observed.all_seen(bundle):
        place = {k: x.ref.get(k) for k in ("kind", "route", "operation")}
        store.put(x.key, x.definition, definitions.describe(x.definition), provenance=Provenance.OBSERVED, confidence=Confidence.MEDIUM, ref=x.ref,
                  commit_sha=run.commit_sha, mine=lambda ref, place=place: {k: ref.get(k) for k in place} == place)
    # Only a form that was seen again without the limit has lost it. A page that this run did not reach says nothing.
    routes = {p.route for p in bundle.pages if p.forms}
    store.retire(lambda ref: (ref.get("kind") == "form" and ref.get("route") in routes) or (ref.get("kind") == "openapi" and bool(bundle.openapi)))
    db.flush()
    find_conflicts(db, run.project_id)
    return list(dict.fromkeys(store.changed))


def _weight(r: BusinessRule) -> int:
    return 2 if decided(r) else 1 if r.provenance in BINDING else 0


def _refused(rows: list[BusinessRule]) -> tuple[dict[str, str], set[str]]:
    """(what each rule says, what a person rejected). A rejected claim does not come back through another place in the code."""
    said = {r.id: definitions.canonical(definitions.parse(r.definition)) + (r.statement if r.kind == "statement" else "") for r in rows}
    return said, {said[r.id] for r in rows if r.status == "rejected"} - {said[r.id] for r in rows if r.status == "confirmed"}


def find_conflicts(db: Session, project_id: str) -> None:
    """Fills `conflicts`. Nothing is chosen between equals: both carry it. A form that takes less or more than the code allows is a
    question about the form, so the weaker claim carries the conflict and the stronger one shows it as `disputed_by`."""
    rows = _rows(db, project_id)
    said, refused = _refused(rows)
    active = [(r, definitions.parse(r.definition)) for r in rows if r.status not in CLOSED and said[r.id] not in refused]
    found: dict[str, set[str]] = defaultdict(set)
    groups: dict[tuple[str, str], list[tuple[BusinessRule, Any]]] = defaultdict(list)
    for r, d in active:
        if definitions.impossible(d):
            found[r.id].add(r.id)
        # Two rules can only contradict each other when they are of one kind and about one thing.
        about = definitions.operation(d.operation) if isinstance(d, PermissionRule) else definitions.entity_of(d)
        groups[r.kind, about].append((r, d))
    for group in groups.values():
        for i, (a, x) in enumerate(group):
            for b, y in group[i + 1:]:
                if definitions.contradict(x, y):
                    if _weight(a) <= _weight(b):
                        found[a.id].add(b.id)
                    if _weight(b) <= _weight(a):
                        found[b.id].add(a.id)
    for r in rows:
        now = sorted(found.get(r.id, ()))
        if sorted(r.conflicts) != now:
            r.conflicts = now
    db.flush()


def usable(db: Session, project_id: str, *, feature_ids: Iterable[str] | None = None) -> list[BusinessRule]:
    """Rules that tests may use, each statement once and from its strongest origin. Look at `is_binding` before calling a violation a
    defect. A claim that a person rejected is not used, wherever else it was read."""
    rows = _rows(db, project_id)
    said, refused = _refused(rows)
    wanted = None if feature_ids is None else set(feature_ids)
    best: dict[str, BusinessRule] = {}
    for r in sorted(rows, key=lambda r: (_ORDER.index(Provenance(r.provenance)), bool(r.conflicts), r.id)):
        if r.status not in CLOSED and said[r.id] not in refused and (wanted is None or r.feature_id in wanted):
            best.setdefault(said[r.id], r)
    return sorted(best.values(), key=lambda r: r.id)


def record_results(db: Session, run_id: str) -> None:
    """The outcome of each rule in this run. A violation has to fail twice; one that could not be repeated is no verdict."""
    run = db.get(TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    E, V = ScenarioExecution, ScenarioVersion
    results: dict[str, set[str]] = defaultdict(set)
    executions = [(e, spec.get("rule_keys") or []) for e, spec in db.execute(select(E, V.spec).join(V, V.id == E.scenario_version_id).where(
        E.run_id == run_id, E.purpose.in_(["test", "reproduce"])).order_by(E.id))]
    repeated = {e.scenario_version_id for e, _ in executions if e.purpose == "reproduce" and _broken(e)}
    for e, keys in executions:
        if e.purpose != "test" or not keys:
            continue
        verdict = "held" if e.status == ExecutionResultStatus.PASSED else \
            "violated" if _broken(e) and not e.flaky and e.scenario_version_id in repeated else "blocked"
        for key in keys:
            results[key].add(verdict)
    if not results:
        return
    for r in db.scalars(select(BusinessRule).where(BusinessRule.project_id == run.project_id, BusinessRule.key.in_(list(results)))):
        got = results[r.key]
        r.last_result = next(v for v in ("violated", "held", "blocked") if v in got)
        r.last_checked_run_id = run_id
    db.flush()


def _broken(e: ScenarioExecution) -> bool:
    """The expectation of the rule failed. A server error on the way is a defect, but it says nothing about the rule."""
    if e.status != ExecutionResultStatus.FAILED or e.failure_classification not in (None, FailureClassification.APPLICATION_FAILURE):
        return False
    failed = [a.get("assertion") or {} for a in (e.result or {}).get("assertions") or [] if a.get("passed") is False]
    return any(a.get("oracle") != "universal" for a in failed)


# ---------------------------------------------------------------- what people do
def _check_feature(db: Session, project_id: str, feature_id: str | None) -> None:
    if feature_id and not db.scalar(select(Feature.id).where(Feature.id == feature_id, Feature.project_id == project_id)):
        raise NotFound("Feature not found")


def create(db: Session, *, organization_id: str, project_id: str, definition: Rule, statement: str, feature_id: str | None,
           user_id: str | None) -> BusinessRule:
    definitions.validate(definition, statement)
    _check_feature(db, project_id, feature_id)
    text = statement.strip() or definitions.describe(definition)
    suffix = definitions.digest(definition)
    if definition.type == "statement":  # type: ignore[attr-defined]
        suffix = hashlib.sha256(text.lower().encode()).hexdigest()[:10]
    key = f"{USER_KEY}{definition.type}:{definitions.subject(definition)[:240]}:{suffix}"  # type: ignore[attr-defined]
    if db.scalar(select(BusinessRule.id).where(BusinessRule.project_id == project_id, BusinessRule.key == key)):
        raise Conflict("This rule already exists")
    r = BusinessRule(organization_id=organization_id, project_id=project_id, feature_id=feature_id, key=key, statement=text, kind=definition.type,  # type: ignore[attr-defined]
                     definition=definitions.dump(definition), provenance=Provenance.USER_SPECIFIED, status="confirmed", confidence=Confidence.HIGH,
                     source_refs=[], conflicts=[], decided_by=user_id, last_result="not_tested")
    db.add(r)
    db.flush()
    find_conflicts(db, project_id)
    return r


def propose(db: Session, *, organization_id: str, project_id: str, definition: Rule, statement: str, feature_id: str | None, basis: str,
            confidence: str, places: list[dict[str, Any]]) -> tuple[BusinessRule, bool]:
    """(rule, whether it is new). A rule that an AI agent read or concluded. It stays an assumption until a person confirms it: tests use
    it, but breaking it alone is no confirmed defect."""
    definitions.validate(definition, statement)
    if definitions.impossible(definition):
        raise Invalid("No value fits this limit")
    _check_feature(db, project_id, feature_id)
    text = statement.strip() or definitions.describe(definition)

    def said(d: Rule, sentence: str) -> str:
        return definitions.canonical(d) + (" ".join(sentence.lower().split()) if d.type == "statement" else "")  # type: ignore[attr-defined]

    rows, mine = _rows(db, project_id), said(definition, text)
    same = [r for r in rows if said(definitions.parse(r.definition), r.statement) == mine]
    if known := next((r for r in same if r.status not in CLOSED), None):
        return known, False
    if any(r.status == "rejected" for r in same):
        raise Conflict("A person rejected this rule. Do not use it.", code="rule_rejected")
    if sum(r.key.startswith(AGENT_KEY) and r.status == "proposed" for r in rows) >= MOST_PROPOSED:
        raise Conflict("Too many proposed rules wait for a decision. Ask a person to go through them first.", code="too_many_proposals")
    kind = definition.type  # type: ignore[attr-defined]
    r = BusinessRule(organization_id=organization_id, project_id=project_id, feature_id=feature_id, kind=kind, statement=text,
                     key=f"{AGENT_KEY}{kind}:{definitions.subject(definition)[:200]}:{hashlib.sha256(mine.encode()).hexdigest()[:10]}",
                     definition=definitions.dump(definition), provenance=Provenance.INFERRED, status="proposed", confidence=confidence,
                     source_refs=[{**p, "kind": "agent", "basis": basis} for p in places] or [{"kind": "agent", "basis": basis}],
                     conflicts=[], last_result="not_tested")
    db.add(r)
    db.flush()
    find_conflicts(db, project_id)
    return r, True


def edit(db: Session, r: BusinessRule, *, definition: Rule | None, statement: str | None, user_id: str | None) -> None:
    """The person now vouches for what the rule says."""
    new = definition if definition is not None else definitions.parse(r.definition)
    if new.type != r.kind:
        raise Invalid("The kind of a rule cannot change. Reject this one and create another.")
    changed = definitions.canonical(new) != definitions.canonical(definitions.parse(r.definition))
    text = (statement or "").strip() or (definitions.describe(new) if changed else r.statement)
    definitions.validate(new, text)
    if changed:
        r.last_result, r.last_checked_run_id = "not_tested", None
    r.definition, r.statement = definitions.dump(new), text
    confirm(db, r, user_id)


def confirm(db: Session, r: BusinessRule, user_id: str | None) -> None:
    if definitions.impossible(definitions.parse(r.definition)):
        raise Invalid("No value fits this limit. Correct it first.")
    r.status, r.provenance, r.confidence, r.decided_by = "confirmed", Provenance.USER_SPECIFIED, Confidence.HIGH, user_id
    db.flush()
    find_conflicts(db, r.project_id)


def reject(db: Session, r: BusinessRule, user_id: str | None) -> None:
    r.status, r.decided_by = "rejected", user_id
    db.flush()
    find_conflicts(db, r.project_id)


def delete(db: Session, r: BusinessRule) -> None:
    if not r.key.startswith(USER_KEY):
        raise Conflict("Only a rule that a person wrote can be deleted. Reject this one instead, so that it does not come back.")
    project_id = r.project_id
    db.delete(r)
    db.flush()
    find_conflicts(db, project_id)


def disputes(db: Session, project_id: str) -> dict[str, list[str]]:
    """rule id -> unsettled rules that contradict it"""
    out: dict[str, list[str]] = defaultdict(list)
    for id_, conflicts in db.execute(select(BusinessRule.id, BusinessRule.conflicts).where(
            BusinessRule.project_id == project_id, func.cardinality(BusinessRule.conflicts) > 0).order_by(BusinessRule.id)):
        for other in conflicts:
            if other != id_:
                out[other].append(id_)
    return out


def suggest(db: Session, *, organization_id: str, project_id: str, source: str, statements: list[tuple[str, str]]) -> None:
    """(key, sentence) of usual rules for such an application. Assumptions: `inferred` until a person confirms one."""
    store = _Store(db, organization_id, project_id)

    def mine(ref: dict[str, Any]) -> bool:
        return ref.get("kind") == source

    for key, statement in statements:
        row = store.rows.get(key)
        if row is not None and decided(row):
            store.seen.add(key)
            continue
        store.put(key, StatementRule(), statement, provenance=Provenance.INFERRED, confidence=Confidence.LOW, ref={"kind": source}, commit_sha=None, mine=mine)
    store.retire(mine)
    db.flush()
