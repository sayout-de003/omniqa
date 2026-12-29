"""How good is this version, and how much of that was shown? Computed from stored results when a run ends."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import EvidenceType, FailureClassification, FindingClassification, Operation
from omniqa_contracts.protocol import ScenarioResult
from omniqa_contracts.quality import Dimension as D
from omniqa_contracts.quality import DimensionStatus
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...core.errors import NotFound
from ...db import models as m
from ..defect_intelligence import classify, counting
from ..knowledge_graph.paths import normalize
from .readiness import ReadinessFacts, ReadinessRules, evaluate
from .scoring import REGRESSION, UNKNOWN_BREADTH, WEIGHTS, Defect, Tally, judge, overall

F = FindingClassification
CONFIRMED = {F.CONFIRMED_BUG, F.REGRESSION, F.SECURITY_VULNERABILITY, F.PERFORMANCE_DEGRADATION, F.VISUAL_DEFECT, F.ACCESSIBILITY_DEFECT}
# A supported usability problem or a wrong setting is a fact about the product, though not a broken function.
ISSUES = CONFIRMED | {F.UX_CONCERN, F.CONFIGURATION_ISSUE}
NOT_ABOUT_THE_PRODUCT = {F.FLAKY_TEST, F.UNVERIFIED, F.INFRASTRUCTURE_FAILURE, F.ENVIRONMENT_FAILURE}
OPEN = counting.OPEN
AUDIT_DIMENSION = {"accessibility": D.ACCESSIBILITY, "performance": D.PERFORMANCE, "visual": D.VISUAL, "layout": D.VISUAL,
                   "security_headers": D.SECURITY, "ux": D.UX}
CHECK_DIMENSION = {"database": D.DATA_INTEGRITY, "load": D.PERFORMANCE, "rules": D.SECURITY, "dependencies": D.SECURITY}
AT_LEAST_MEDIUM = ("critical", "high", "medium")


def dimension_of(f: m.Finding) -> str:
    return f.dimension or classify.dimension(classification=f.classification)


def policy(db: Session, project_id: str) -> tuple[dict[str, float], ReadinessRules]:
    row = db.scalar(select(m.QualityPolicy).where(m.QualityPolicy.project_id == project_id))
    if row is None:
        return dict(WEIGHTS), ReadinessRules()
    return ({k: float(row.weights.get(k, v)) for k, v in WEIGHTS.items()},
            ReadinessRules(**{k: v for k, v in row.rules.items() if k in ReadinessRules.model_fields}))


def for_run(db: Session, run_id: str) -> m.QualityAssessment | None:
    return db.scalar(select(m.QualityAssessment).where(m.QualityAssessment.run_id == run_id))


class _Run:
    """The stored facts of one run, read once."""

    def __init__(self, db: Session, run: m.TestRun):
        self.db, self.run = db, run
        E, S, V, X = m.ScenarioExecution, m.Scenario, m.ScenarioVersion, m.Finding
        self.tests = [tuple(r) for r in db.execute(select(E, S, V.spec["rule_keys"]).join(S, S.id == E.scenario_id).join(
            V, V.id == E.scenario_version_id).where(E.run_id == run.id, E.purpose == "test").order_by(S.priority, E.id))]
        self.findings = list(db.scalars(select(X).where(X.project_id == run.project_id, X.status.in_(OPEN)).order_by(X.id)))
        self.open = [f for f in self.findings if counting.counts(f) and f.classification not in NOT_ABOUT_THE_PRODUCT]
        # With those that repeat another one's cause: their page or scenario is broken all the same.
        self.real = [f for f in self.findings if (f.verification or {}).get("verdict") != "rejected" and f.classification not in (
            *counting.NO_DEFECT, *NOT_ABOUT_THE_PRODUCT)]
        self.by_key = {f.key: f for f in db.scalars(select(X).where(X.project_id == run.project_id, X.last_run_id == run.id))}
        self.features = list(db.scalars(select(m.Feature).where(
            m.Feature.project_id == run.project_id, m.Feature.review.not_in(["excluded", "merged"])).order_by(m.Feature.name)))
        self.rules = list(db.scalars(select(m.BusinessRule).where(
            m.BusinessRule.project_id == run.project_id, m.BusinessRule.status.not_in(["rejected", "outdated"])).order_by(m.BusinessRule.key)))
        self.outcome = {e.id: self._outcome(e, s) for e, s, _ in self.tests}

    def _outcome(self, e: m.ScenarioExecution, s: m.Scenario) -> tuple[str, str]:
        """(passed | failed | flaky | blocked, why). A failure that the second look blames on the test is no result."""
        said = str((e.result or {}).get("summary") or "")
        if s.quarantined:
            return "blocked", "The scenario is quarantined."
        if e.flaky:
            return "flaky", ""
        if e.status == "passed":
            return "passed", ""
        if e.status != "failed":
            return "blocked", said or f"It ended as {e.status}."
        result = ScenarioResult.model_validate(e.result) if e.result else None
        if result is None or not classify.is_application_failure(e.status, e.failure_classification, result):
            return "blocked", said or "The test failed for a reason of its own."
        f = self.by_key.get(classify.scenario_finding_key(s.key, result)[:400])
        v = (f.verification or {}) if f else {}
        if v.get("verdict") == "rejected" or v.get("group"):
            return "blocked", v.get("reason") or "The second look rejected this failure."
        return "failed", ""

    def tested_features(self) -> set[str]:
        done = {s.feature_id for e, s, _ in self.tests if self.outcome[e.id][0] in ("passed", "failed")}
        return done | {f.parent_id for f in self.features if f.id in done and f.parent_id}  # an area is covered by what is in it


def _tallies(x: _Run) -> dict[str, Tally]:
    out = {str(d): Tally(d) for d in D}
    for e, s, rule_keys in x.tests:
        outcome, why = x.outcome[e.id]
        out[classify.dimension(category=s.category, rule_keys=rule_keys or [])].add(outcome, s.risk, why)
    _add_audits(x, out)
    _add_checks(x, out)
    _add_exploration(x, out)

    features, tested = {f.id for f in x.features}, x.tested_features()
    functional = out[D.FUNCTIONAL]
    if features:
        functional.breadth = len(features & tested) / len(features)
        functional.breadth_text = f"{len(features & tested)} of {len(features)} known features were tested."
    else:
        functional.breadth, functional.breadth_text = UNKNOWN_BREADTH, "No feature is known, so it is not known what is missing."
    business = out[D.BUSINESS_LOGIC]
    usable = [r for r in x.rules if r.kind != "statement"]
    checked = [r for r in usable if r.last_checked_run_id == x.run.id and r.last_result in ("held", "violated")]
    if usable:
        business.breadth = len(checked) / len(usable)
        business.breadth_text = f"{len(checked)} of {len(usable)} known business rules were tested in this run."
    else:
        business.breadth, business.breadth_text = UNKNOWN_BREADTH, "No business rule that can be checked is known."
    if statements := len(x.rules) - len(usable):
        business.notes.append(f"{statements} rules can only be checked by a person.")
    for f in x.open:
        out[dimension_of(f)].defects.append(Defect(f.title, f.severity, f.confidence, f.classification in ISSUES))
    advice = sum(f.classification == F.IMPROVEMENT and (f.verification or {}).get("verdict") != "rejected" for f in x.findings)
    product = out[D.PRODUCT]
    product.for_people = True
    product.notes.append("Whether the product serves its purpose is for people to judge.")
    if advice:
        product.extra["suggestions"] = advice
        product.notes.append(f"{advice} suggestions for improvement are open.")
    if walks := x.db.scalar(select(func.count()).select_from(m.Walkthrough).where(m.Walkthrough.run_id == x.run.id)):
        product.extra["walkthroughs"] = out[D.UX].extra["walkthroughs"] = walks
        out[D.UX].notes.append(f"{walks} walkthroughs of a workflow were reviewed.")
    return out


def _add_audits(x: _Run, out: dict[str, Tally]) -> None:
    """One check per page and kind of audit. A page fails when it has an open defect of that dimension from this run."""
    bad: dict[str, set[str]] = defaultdict(set)
    headers = False
    for f in x.real:
        if f.last_run_id == x.run.id and f.severity != "info" and not f.scenario_id:
            bad[dimension_of(f)].add(normalize(urlsplit(f.page_url).path))
            headers |= f.key.startswith(("obs:missing_header:", "obs:insecure_cookie:"))
    jobs = x.db.scalars(select(m.TestJob).where(m.TestJob.run_id == x.run.id, m.TestJob.operation == Operation.BROWSER_AUDIT).order_by(m.TestJob.id))
    captured = {normalize(urlsplit(str(d.get("url") or "")).path) for d in x.db.scalars(select(m.EvidenceAsset.data).where(
        m.EvidenceAsset.run_id == x.run.id, m.EvidenceAsset.type == EvidenceType.UX_CAPTURE))}
    header_checks: set[str] = set()  # a property of the server, not of each page
    for job in jobs:
        given = (job.payload or {}).get("input") or {}
        done = job.status == "completed"
        output = ((job.result or {}).get("output") or {}) if done else {}
        metrics = {normalize(k): v for k, v in (output.get("metrics") or {}).items() if isinstance(v, dict)}
        skipped = {normalize(urlsplit(str(s.get("url") or "")).path) for s in output.get("skipped") or []}
        pages = [normalize(urlsplit(url).path) for url in given.get("urls") or []]
        opened = {p for p in pages if done and p not in skipped and not {"redirected_to", "status"} & set(metrics.get(p, {}))}
        for name in given.get("checks") or []:
            if name not in AUDIT_DIMENSION:
                continue
            d = AUDIT_DIMENSION[name]
            if name == "security_headers":
                header_checks.add("failed" if headers else "passed" if opened else "blocked")
                continue
            for page in pages:
                about = metrics.get(page, {})
                if not done:
                    out[d].add("blocked", why="The page audit did not finish.")
                elif page not in opened:
                    out[d].add("blocked", why="The page could not be opened for the audit.")
                elif name == "accessibility" and "axe" not in about or name == "performance" and "ttfb_ms" not in about or (
                        name == "ux" and page not in captured):
                    out[d].add("blocked", why="The audit recorded nothing for the page.")
                elif name == "layout" and output.get("complete") is False:
                    out[d].add("blocked", why="The audit ran out of time.")
                elif name == "visual" and not any(k.startswith("visual_change_") for k in about):
                    out[d].add("blocked", why="There is no approved picture to compare the page with.")
                else:
                    out[d].add("failed" if page in bad[d] else "passed")
    if header_checks:
        outcome = next(o for o in ("failed", "passed", "blocked") if o in header_checks)
        out[D.SECURITY].add(outcome, why="No page could be opened to read its security headers.")


def _add_checks(x: _Run, out: dict[str, Tally]) -> None:
    for name, state in (x.run.summary.get("checks") or {}).items():
        if name not in CHECK_DIMENSION:
            continue
        t, metrics = out[CHECK_DIMENSION[name]], state.get("metrics") or {}
        if state.get("status") not in ("completed", "partial"):
            t.add("blocked", "high", state.get("reason") or "The check did not finish.")
        elif name == "load" and not metrics.get("thresholds"):
            t.add("blocked", "high", "The load test has no thresholds, so it measured and judged nothing.")
        elif state.get("findings"):
            t.add("failed", "high")
        elif state["status"] == "partial":
            t.add("blocked", "high", state.get("reason") or "The check was not complete.")
        else:
            t.add("passed", "high")


def _add_exploration(x: _Run, out: dict[str, Tally]) -> None:
    t, H = out[D.EXPLORATORY], m.MissionHypothesis
    for status in x.db.scalars(select(m.TestJob.status).where(m.TestJob.run_id == x.run.id, m.TestJob.operation.in_(
            [Operation.BROWSER_DISCOVER, Operation.MOBILE_DISCOVER, Operation.DESKTOP_DISCOVER]))):
        t.add("passed" if status == "completed" else "blocked", why="The exploration did not finish.")
    real = {f.id for f in x.real}
    for outcome, finding_id in x.db.execute(select(H.outcome, H.finding_id).join(m.Mission, m.Mission.id == H.mission_id).where(
            m.Mission.run_id == x.run.id)):
        if outcome in ("held", "refuted"):
            t.add("failed" if finding_id in real else "passed")
        else:
            t.add("blocked", why="An idea of a mission was not tried to its end.")


# ---------------------------------------------------------------- regression and readiness
def _regression(x: _Run) -> tuple[float, float | None, list[str] | None]:
    """(coverage, score, titles of tests that fail now and passed before). None without an earlier comparable run."""
    row = x.db.scalar(select(m.RegressionResult).where(m.RegressionResult.run_id == x.run.id))
    if row is None or row.baseline_run_id is None:
        return 0.0, None, None
    E = m.ScenarioExecution
    before = set(x.db.scalars(select(E.scenario_id).where(E.run_id == row.baseline_run_id, E.purpose == "test", E.status.in_(["passed", "failed"]))))
    now = {s.id: s for e, s, _ in x.tests if x.outcome[e.id][0] in ("passed", "failed")}
    both = before & now.keys()
    broken = [now[i].title for i in row.newly_failing if i in now]
    if not both:
        return 0.0, None, broken
    return len(both) / len(x.tests), 100 * (1 - len(broken) / len(both)), broken


def _critical_rules(x: _Run, facts: ReadinessFacts) -> None:
    """ A result of another run counts only when it was about the same commit."""
    critical = {f.id for f in x.features if f.risk == "critical"}
    mine = [r for r in x.rules if r.status == "confirmed" or r.provenance == "user_specified" or r.feature_id in critical]
    runs = {r.last_checked_run_id for r in mine if r.last_checked_run_id}
    same = {x.run.id}
    if runs and x.run.commit_sha:
        same |= set(x.db.scalars(select(m.TestRun.id).where(m.TestRun.id.in_(runs), m.TestRun.commit_sha == x.run.commit_sha)))
    tested = [r for r in mine if r.last_checked_run_id in same and r.last_result in ("held", "violated")]
    done = {r.id for r in tested}
    missing = [r for r in mine if r.id not in done]
    facts.rules_total = len(mine)
    facts.rules_untested = [r.statement for r in missing if r.kind != "statement"]
    facts.rules_for_people = [r.statement for r in missing if r.kind == "statement"]
    facts.rules_broken = [r.statement for r in tested if r.last_result == "violated"]


def _workflows(x: _Run, facts: ReadinessFacts) -> None:
    """Critical scenarios of this run, and critical features without any."""
    named = set()
    for e, s, _ in x.tests:
        if s.risk != "critical" and s.priority != 1:
            continue
        facts.workflows_total += 1
        named.add(s.feature_id)
        outcome, why = x.outcome[e.id]
        if outcome == "failed":
            facts.workflows_failed.append(s.title)
        elif e.failure_classification == FailureClassification.POLICY_BLOCKED and (e.result or {}).get("summary"):
            facts.workflows_blocked.append(f"{s.title} ({why})")
        elif outcome != "passed":
            facts.workflows_missing.append(f"{s.title} ({why or outcome})")
    tested = x.tested_features()
    for f in x.features:
        if f.risk == "critical" and f.id not in named | tested:
            facts.workflows_total += 1
            facts.workflows_missing.append(f.name)


def _readiness_facts(x: _Run, regressions: list[str] | None) -> ReadinessFacts:
    facts = ReadinessFacts(regressions=regressions)
    serious = [f for f in x.open if f.severity == "critical"]
    facts.critical_security = [f.title for f in serious if dimension_of(f) == D.SECURITY]
    facts.critical_defects = [f.title for f in serious if f.classification in CONFIRMED]
    for f in x.open:
        if f.severity in AT_LEAST_MEDIUM:
            facts.performance_defects += dimension_of(f) == D.PERFORMANCE
            facts.accessibility_defects += dimension_of(f) == D.ACCESSIBILITY
    _critical_rules(x, facts)
    _workflows(x, facts)
    judged = [e.id for e, _, _ in x.tests if x.outcome[e.id][0] in ("passed", "failed")]
    facts.evaluated = len(judged)
    A = m.EvidenceAsset
    facts.with_evidence = x.db.scalar(select(func.count(func.distinct(A.scenario_execution_id))).where(
        A.run_id == x.run.id, A.scenario_execution_id.in_(judged))) or 0 if judged else 0
    paints = [v["lcp_ms"] for v in (x.run.summary.get("page_metrics") or {}).values() if isinstance(v, dict) and isinstance(v.get("lcp_ms"), int | float)]
    facts.slowest_paint_ms = max(paints, default=None)
    tested = x.tested_features()
    facts.features_total = len(x.features)
    facts.features_untested = [f.name for f in x.features if f.id not in tested]
    return facts


def assess(db: Session, run_id: str) -> m.QualityAssessment:
    """Safe to repeat: one row per run. Call it when the findings are final, before the gate and the report."""
    run = db.get(m.TestRun, run_id)
    if run is None:
        raise NotFound("Run not found")
    db.flush()
    weights, rules = policy(db, run.project_id)
    x = _Run(db, run)
    tallies = _tallies(x)
    covered, value, broken = _regression(x)
    result = overall(tallies, weights, (covered, value))
    dimensions = [judge(tallies[d], weights.get(d, 0.0)) for d in D]
    row = for_run(db, run_id)
    if row is None:
        row = m.QualityAssessment(organization_id=run.organization_id, project_id=run.project_id, run_id=run_id)
        db.add(row)
    row.index, row.coverage, row.scores, row.dimensions = result["index"], result["coverage"], result["scores"], dimensions
    row.readiness = evaluate(rules, _readiness_facts(x, broken), dimensions)
    row.commit_sha = run.commit_sha
    db.flush()
    return row


# ---------------------------------------------------------------- reading
def summary(row: m.QualityAssessment) -> dict[str, Any]:
    """For reports: plain data, as stored."""
    return {"index": row.index, "coverage": row.coverage, "scores": row.scores, "dimensions": row.dimensions, "readiness": row.readiness}


def find_version(db: Session, project_id: str, ref: str) -> tuple[m.QualityAssessment, m.TestRun]:
    """The newest assessment of a run id, an application version or a commit (at least 7 characters)."""
    A, R = m.QualityAssessment, m.TestRun
    named = (R.id == ref) | (R.application_version == ref)
    if len(ref) >= 7:
        named |= R.commit_sha.startswith(ref.lower(), autoescape=True)
    row = db.execute(select(A, R).join(R, R.id == A.run_id).where(A.project_id == project_id, R.project_id == project_id, named)
                     .order_by((R.id == ref).desc(), A.id.desc()).limit(1)).first()
    if row is None:
        raise NotFound("No assessment of this version was found")
    return row[0], row[1]


def compare(db: Session, project_id: str, base: str, head: str) -> dict[str, Any]:
    (a, run_a), (b, run_b) = find_version(db, project_id, base), find_version(db, project_id, head)
    old, new = ({d["dimension"]: d for d in row.dimensions} for row in (a, b))

    def change(x: float | None, y: float | None) -> float | None:
        return None if x is None or y is None else round(y - x, 3)

    notes = []
    if run_a.environment_id != run_b.environment_id:
        notes.append("The two versions were tested in different environments.")
    if abs(a.coverage - b.coverage) > 0.1:
        notes.append("One version was tested much more than the other, so a different index may only show that.")
    if a.scores.get("weights") != b.scores.get("weights"):
        notes.append("The weights were changed in between.")
    if a.index is None or b.index is None:
        notes.append("At least one version was tested too little for an index.")
    X = m.Finding
    found = [{"id": f.id, "title": f.title, "severity": f.severity, "change": label} for label, where in (
        ("new", (X.first_run_id == run_b.id, counting.counted())), ("fixed", (X.last_run_id == run_b.id, X.status == "verified_fixed")))
        for f in db.scalars(select(X).where(X.project_id == project_id, *where).order_by(X.id).limit(200))] if run_a.id != run_b.id else []
    return {
        "base": (a, run_a), "head": (b, run_b), "index_change": change(a.index, b.index), "coverage_change": change(a.coverage, b.coverage),
        "comparable": not notes, "notes": notes, "findings": found,
        "dimensions": [{"dimension": k, "name": new[k]["name"], "status_before": old[k]["status"] if k in old else DimensionStatus.NOT_TESTED,
                        "status_after": new[k]["status"], "score_change": change(old.get(k, {}).get("score"), new[k]["score"]),
                        "coverage_change": change(old.get(k, {}).get("coverage", 0.0), new[k]["coverage"])} for k in new]}


# ---------------------------------------------------------------- how well do the tests work?
def _percent(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def effectiveness(db: Session, project_id: str, start: datetime, end: datetime, limit: int = 100) -> dict[str, Any]:
    """Which techniques and scenarios found defects that the second look upheld."""
    E, S, V, X = m.ScenarioExecution, m.Scenario, m.ScenarioVersion, m.Finding
    technique = func.coalesce(func.nullif(V.spec["technique"].astext, ""), S.category)
    period = (E.project_id == project_id, E.purpose == "test", E.finished_at >= start, E.finished_at < end)
    rows: dict[str, dict[str, Any]] = {}
    about = {i: (title, name) for i, title, name in db.execute(select(S.id, S.title, technique).join(
        V, (V.scenario_id == S.id) & (V.version == S.current_version)).where(S.project_id == project_id))}

    def of(scenario_id: str) -> dict[str, Any]:
        title, name = about.get(scenario_id, ("", ""))
        return rows.setdefault(scenario_id, {"scenario_id": scenario_id, "title": title, "technique": name, "executions": 0, "evaluated": 0,
                                             "flaky": 0, "upheld": 0, "doubtful": 0, "rejected": 0, "dismissed": 0})

    for scenario_id, status, flaky, n in db.execute(select(E.scenario_id, E.status, E.flaky, func.count()).where(*period).group_by(
            E.scenario_id, E.status, E.flaky)):
        r = of(scenario_id)
        r["executions"] += n
        r["evaluated"] += n if status in ("passed", "failed") else 0
        r["flaky"] += n if flaky else 0
    totals = dict.fromkeys(["findings", "upheld", "doubtful", "rejected", "dismissed"], 0)
    for f in db.scalars(select(X).where(X.project_id == project_id, X.created_at >= start, X.created_at < end,
                                        X.classification.not_in([F.FLAKY_TEST, F.IMPROVEMENT]), ~X.root_cause.has_key(counting.LINK))):
        verdict = "dismissed" if f.status == "dismissed" else (f.verification or {}).get("verdict")
        totals["findings"] += 1
        if verdict not in totals:
            continue
        # The second look found nothing against it, but it was never more than a possible defect.
        if verdict == "upheld" and f.classification not in ISSUES:
            verdict = "doubtful"
        totals[verdict] += 1
        if f.scenario_id:
            of(f.scenario_id)[verdict] += 1
    keys = ("executions", "evaluated", "flaky", "upheld", "doubtful", "rejected", "dismissed")
    groups: dict[str, dict[str, Any]] = {}
    for r in rows.values():
        g = groups.setdefault(r["technique"], {"technique": r["technique"], "scenarios": 0, **dict.fromkeys(keys, 0)})
        g["scenarios"] += 1
        for k in keys:
            g[k] += r[k]

    def shares(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        out = [x | {"upheld_per_100_tests": _percent(x["upheld"], x["evaluated"]), "flaky_percent": _percent(x["flaky"], x["evaluated"])}
               for x in items]
        return sorted(out, key=lambda x: (-x["upheld"], x["rejected"] + x["dismissed"], -x["evaluated"], x.get("title") or x["technique"]))

    evaluated, flaky = (sum(r[k] for r in rows.values()) for k in ("evaluated", "flaky"))
    return {"from": start, "to": end, "evaluated": evaluated, "flaky_percent": _percent(flaky, evaluated), **totals,
            "dismissed_percent": _percent(totals["dismissed"], totals["findings"]), "rejected_percent": _percent(totals["rejected"], totals["findings"]),
            "techniques": shares(groups.values()), "scenarios": shares(rows.values())[:limit]}


def set_policy(db: Session, project: m.Project, weights: dict[str, float], rules: ReadinessRules) -> m.QualityPolicy:
    row = db.scalar(select(m.QualityPolicy).where(m.QualityPolicy.project_id == project.id))
    if row is None:
        row = m.QualityPolicy(organization_id=project.organization_id, project_id=project.id)
        db.add(row)
    row.weights, row.rules = weights, rules.model_dump(mode="json")
    db.flush()
    return row


__all__ = ["REGRESSION", "assess", "compare", "effectiveness", "find_version", "for_run", "policy", "set_policy", "summary"]
