"""Who looks after a scenario. Rules are lines of `pattern owner...`, as in a CODEOWNERS file: the last match decides.

  /shop/billing/      @payments          source files, as in CODEOWNERS
  feature:auth.*      @identity          the key of the feature
  route:/admin/**     lead@example.com   an address that the scenario opens or calls
"""

import re
from collections import defaultdict
from dataclasses import dataclass, field

from omniqa_contracts.scenario import Navigate, ScenarioSpec, http_requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Invalid
from ...db.models import Feature, GraphEdge, GraphNode, OwnershipRules, Scenario, ScenarioVersion, User
from ..knowledge_graph.paths import normalize

_OWNER = re.compile(r"@[\w.-]+(/[\w.-]+)?|[^@\s]+@[^@\s]+\.[^@\s]+")
_DEPENDS = ("includes", "calls", "handled_by", "uses", "served_by", "has_form")
MAX_RULES = 500


@dataclass(frozen=True)
class Rule:
    kind: str  # path | feature | route
    pattern: re.Pattern[str]
    owners: list[str]
    line: int


def _glob(p: str) -> str:
    out = ""
    for token in re.findall(r"\*\*/|/\*\*$|\*\*|\*|\?|[^*?/]+|.", p):
        out += {"**/": "(?:.*/)?", "/**": "(?:/.*)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}.get(token) or re.escape(token)
    return out


def _path_pattern(p: str) -> re.Pattern[str]:
    """As git does it: a slash at the start or in the middle ties the pattern to the root, and a folder covers its content."""
    tied = "/" in p.rstrip("/")
    body = _glob(p.strip("/"))
    inside = "/.*" if p.endswith("/") else "" if p.endswith("/*") else "(?:/.*)?"
    return re.compile(("" if tied else "(?:.*/)?") + body + inside)


def parse(text: str) -> list[Rule]:
    rules = []
    for n, line in enumerate(text.splitlines(), 1):
        words = re.split(r"\s+#", line)[0].split()
        if not words or words[0].startswith("#"):
            continue
        what, *owners = words
        if bad := next((o for o in owners if not _OWNER.fullmatch(o)), None):
            raise Invalid(f"Line {n}: '{bad[:80]}' is not an owner. Use @name, @group/name or an e-mail address.")
        kind, _, rest = what.partition(":")
        if kind in ("feature", "route"):
            if not rest:
                raise Invalid(f"Line {n}: a pattern is missing after '{kind}:'")
            pattern = re.compile(_glob(rest))
        else:
            kind, pattern = "path", _path_pattern(what)
            if not what.strip("/"):
                raise Invalid(f"Line {n}: the pattern is empty")
        rules.append(Rule(kind, pattern, owners, n))
    if len(rules) > MAX_RULES:
        raise Invalid(f"At most {MAX_RULES} rules are possible")
    return rules


@dataclass
class Subject:
    path: set[str] = field(default_factory=set)
    feature: set[str] = field(default_factory=set)
    route: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class Owner:
    owners: list[str]
    source: str  # scenario | rule | none
    line: int | None = None


def owner_of(s: Subject, rules: list[Rule]) -> Owner:
    for r in reversed(rules):
        if any(r.pattern.fullmatch(x) for x in getattr(s, r.kind)):
            return Owner(r.owners, "rule", r.line) if r.owners else Owner([], "none", r.line)
    return Owner([], "none")


def rules_of(db: Session, project_id: str) -> str:
    return db.scalar(select(OwnershipRules.text).where(OwnershipRules.project_id == project_id)) or ""


def _source_files(db: Session, project_id: str, wanted: set[str]) -> dict[str, set[str]]:
    """Feature key -> the code files closest to it. What those files use in turn may belong to anybody."""
    nodes = {i: (kind, key, (data or {}).get("path")) for i, kind, key, data in db.execute(
        select(GraphNode.id, GraphNode.kind, GraphNode.key, GraphNode.data).where(GraphNode.project_id == project_id))}
    after = defaultdict(set)
    for a, b in db.execute(select(GraphEdge.from_id, GraphEdge.to_id).where(GraphEdge.project_id == project_id, GraphEdge.kind.in_(_DEPENDS))):
        after[a].add(b)
    out: dict[str, set[str]] = {}
    for i, (kind, key, _) in nodes.items():
        if kind != "feature" or key not in wanted:
            continue
        files, seen, queue = set(), {i}, [i]
        while queue:
            for n in after[queue.pop()] - seen:
                seen.add(n)
                if nodes[n][2]:
                    files.add(nodes[n][2])
                elif nodes[n][0] != "feature":  # a part of the feature has rules of its own
                    queue.append(n)
        out[key] = files
    return out


def resolve(db: Session, project_id: str, scenario_ids: list[str]) -> dict[str, Owner]:
    """A person who was set on the scenario itself comes first, then the rules."""
    rows = db.execute(select(Scenario.id, User.email, Feature.key, ScenarioVersion.spec).join(
        ScenarioVersion, (ScenarioVersion.scenario_id == Scenario.id) & (ScenarioVersion.version == Scenario.current_version)).outerjoin(
        User, User.id == Scenario.owner_id).outerjoin(Feature, Feature.id == Scenario.feature_id).where(
        Scenario.project_id == project_id, Scenario.id.in_(scenario_ids))).all()
    rules = parse(rules_of(db, project_id))
    files = _source_files(db, project_id, {r.key for r in rows if r.key}) if any(r.kind == "path" for r in rules) else {}
    out = {}
    for id_, email, key, raw in rows:
        if email:
            out[id_] = Owner([email], "scenario")
            continue
        spec = ScenarioSpec.model_validate(raw)
        urls = {x.url for s in spec.steps for x in ([s.do] if isinstance(s.do, Navigate) else http_requests(s.do))}
        keys = {key, spec.feature_key} - {None}
        out[id_] = owner_of(Subject(path=files.get(key, set()), feature=keys, route={normalize(u) for u in urls}), rules)
    return out
