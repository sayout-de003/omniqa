"""Reports about a project or an organization over a period.

Every section says whether its content was measured (a test, a trace or a counter recorded it) or inferred (concluded
from source code, from correlation or by a model). The coverage types are separate rows and are never combined."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from omniqa_contracts.enums import TERMINAL_RUN
from sqlalchemy import Select, and_, case, func, or_, select
from sqlalchemy.orm import Session

from ...db import models as m
from ..ci.service import CONFIRMED
from ..defect_intelligence.counting import counted
from .service import OPEN, SEVERITIES

MAX_ROWS = 500
MEASURED, INFERRED = "measured", "inferred"
E, F, R, S = m.ScenarioExecution, m.Finding, m.TestRun, m.Scenario
NOT_TEST_RUNS = ("discovery", "verify", "checks")
SECURITY_KEYS = ("obs:missing_header:%", "obs:insecure_cookie:%")
COVERAGE = {
    "features": ("Features exercised", "Discovered features with at least one scenario that passed or failed"),
    "scenarios": ("Scenarios evaluated", "Active scenarios that passed or failed"),
    "execution": ("Selected scenarios that finished", "Scenarios of this run that passed or failed"),
    "source": ("Backend routes requested", "Routes in the source code that got at least one request. Not line coverage"),
}


@dataclass
class Scope:
    project: m.Project
    start: datetime
    end: datetime
    environment_id: str | None = None
    branch: str | None = None
    commit_sha: str | None = None
    application_version: str | None = None
    category: str | None = None
    severity: str | None = None

    def runs(self, *columns: Any) -> Select:
        """Runs that ended in the period and match the filters."""
        q = select(*(columns or (R,))).where(
            R.organization_id == self.project.organization_id, R.project_id == self.project.id,
            R.status.in_(TERMINAL_RUN), R.finished_at >= self.start, R.finished_at < self.end)
        for name in ("environment_id", "branch", "commit_sha", "application_version"):
            if value := getattr(self, name):
                q = q.where(getattr(R, name) == value)
        return q

    def tests(self, *columns: Any) -> Select:
        q = select(*columns).select_from(E).join(S, S.id == E.scenario_id).where(
            E.organization_id == self.project.organization_id, E.project_id == self.project.id, E.purpose == "test",
            E.run_id.in_(self.runs(R.id)))
        return q.where(S.category == self.category) if self.category else q

    def findings(self, *columns: Any) -> Select:
        """Findings that a run in scope reported. Their status is the one of today."""
        ids = self.runs(R.id)
        q = select(*(columns or (F,))).where(
            F.organization_id == self.project.organization_id, F.project_id == self.project.id,
            or_(F.first_run_id.in_(ids), F.last_run_id.in_(ids)))
        if self.severity:
            q = q.where(F.severity == self.severity)
        return q

    def dump(self) -> dict[str, Any]:
        names = ("environment_id", "branch", "commit_sha", "application_version", "category", "severity")
        return {"project_id": self.project.id, "project": self.project.name} | {
            n: getattr(self, n) for n in names if getattr(self, n)}


@dataclass
class Section:
    key: str
    title: str
    basis: str = MEASURED
    note: str = ""
    figures: list[dict[str, Any]] = field(default_factory=list)
    columns: list[dict[str, str]] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    truncated: bool = False

    def figure(self, key: str, label: str, value: Any, unit: str = "", *, basis: str = "", note: str = "") -> None:
        self.figures.append({"key": key, "label": label, "value": value, "unit": unit, "basis": basis or self.basis,
                             "note": note})

    def table(self, columns: dict[str, str], rows: list[dict[str, Any]], total: int | None = None) -> "Section":
        """Rows without a basis of their own have the section's."""
        self.columns = [{"key": k, "label": v} for k, v in columns.items()] + [{"key": "basis", "label": "Basis"}]
        self.total = len(rows) if total is None else total
        self.rows = [{"basis": self.basis} | r for r in rows[:MAX_ROWS]]
        self.truncated = self.total > len(self.rows)
        return self


def _count(db: Session, q: Select) -> int:
    return db.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0


def _percent(part: int, whole: int) -> float | None:
    return round(100 * part / whole, 1) if whole else None


def _basis(f: m.Finding) -> str:
    return MEASURED if f.evidence_level in ("deterministic", "runtime") else INFERRED


_RANK = {s: i for i, s in enumerate(SEVERITIES)}
_BY_SEVERITY = case(_RANK, value=F.severity, else_=9)


def _words(s: str | None) -> str:
    return (s or "").replace("_", " ")


# ---------------------------------------------------------------- shared sections
def _outcomes(db: Session, scope: Scope, extra: Any = None) -> dict[str, int]:
    """Same rules as a run report: flaky is neither passed nor failed; blocked and cancelled were not evaluated."""
    q = scope.tests(E.status, E.flaky, func.count()).group_by(E.status, E.flaky)
    out = dict.fromkeys(["passed", "failed", "flaky", "skipped", "not_evaluated"], 0)
    for status, flaky, n in db.execute(q if extra is None else q.where(extra)):
        out["flaky" if flaky else status if status in ("passed", "failed", "skipped") else "not_evaluated"] += n
    return out


def _results(db: Session, scope: Scope, title: str = "Test results", extra: Any = None) -> Section:
    s = Section("results", title, note="All scenario executions of the runs in this report, without repeats that only "
                                       "reproduce a failure or check a fix.")
    n = _outcomes(db, scope, extra)
    s.figure("executions", "Executions", sum(n.values()))
    for key, label in (("passed", "Passed"), ("failed", "Failed"), ("flaky", "Flaky"), ("skipped", "Skipped"),
                       ("not_evaluated", "Not evaluated")):
        s.figure(key, label, n[key])
    evaluated = n["passed"] + n["failed"] + n["flaky"]
    s.figure("pass_rate", "Passed, of those evaluated", _percent(n["passed"], evaluated), "%")
    return s


def _latest(db: Session, scope: Scope) -> m.TestRun | None:
    return db.scalar(scope.runs().where(R.kind.not_in(NOT_TEST_RUNS)).order_by(R.finished_at.desc()).limit(1))


def _coverage(run: m.TestRun | None) -> Section:
    s = Section("coverage", "Coverage of the latest test run", note=(
        "Four separate measurements. They cannot be added or averaged." if run else "No test run ended in this period."))
    found = run.summary.get("coverage", {}) if run else {}
    rows = []
    for key, (label, meaning) in COVERAGE.items():
        c = found.get(key) or {}
        rows.append({"type": label, "covered": c.get("covered"), "total": c.get("total"), "percent": c.get("percent"),
                     "meaning": meaning, "note": c.get("note") or ("" if c.get("percent") is not None else "Not measured")})
    rows.append({"type": "Lines of code", "covered": None, "total": None, "percent": None,
                 "meaning": "Lines that ran during the tests", "note": "Not measured"})
    return s.table({"type": "Type", "covered": "Covered", "total": "Total", "percent": "Percent", "meaning": "Meaning",
                    "note": "Note"}, rows)


def _finding_tables(db: Session, scope: Scope, title: str, *where: Any) -> list[Section]:
    q = scope.findings().where(*where)
    total = _count(db, q)
    found = list(db.scalars(q.order_by(_BY_SEVERITY, F.id).limit(MAX_ROWS)))
    counts = Section("finding_counts", f"{title}: totals")
    grouped = {k: n for k, n in db.execute(scope.findings(F.severity, func.count()).where(
        *where, F.status.in_(OPEN), counted()).group_by(F.severity))}
    counts.figure("reported", "Reported", total)
    counts.figure("open", "Open now", sum(grouped.values()))
    for severity in SEVERITIES:
        counts.figure(f"open_{severity}", f"Open, {severity}", grouped.get(severity, 0))
    table = Section("findings", title, note=(
        "Measured: an assertion or a runtime signal showed it. Inferred: concluded from several signals, from source "
        "code or by a model, and not yet shown by a test.")).table(
        {"id": "ID", "title": "Finding", "classification": "Type", "severity": "Severity", "confidence": "Confidence",
         "status": "Status", "reproduced": "Reproduced", "page_url": "Page", "expected": "Expected", "actual": "Actual"},
        [{"id": f.id, "title": f.title, "classification": _words(f.classification), "severity": f.severity,
          "confidence": f.confidence, "status": _words(f.status), "reproduced": f"{f.reproduced_count} of {f.attempted_count}",
          "page_url": f.page_url, "expected": f.expected, "actual": f.actual, "basis": _basis(f)} for f in found], total)
    causes = [{"id": f.id, "title": f.title, "cause": f.root_cause.get("text", ""),
               "confidence": f.root_cause.get("confidence", ""),
               "source": ", ".join(f"{r['path']}:{r.get('line_start') or 1}" for r in f.source_refs[:5] if r.get("path"))}
              for f in found if f.root_cause.get("text") or any(r.get("path") for r in f.source_refs)]
    return [counts, table] + ([Section("causes", "Likely causes and source locations", INFERRED,
        "Suggestions for where to look. They are not confirmed.").table(
        {"id": "Finding ID", "title": "Finding", "cause": "Likely cause", "confidence": "Confidence", "source": "Source"},
        causes)] if causes else [])


# ---------------------------------------------------------------- project reports
def features(db: Session, scope: Scope) -> list[Section]:
    X = m.Feature
    mine = select(X).where(X.organization_id == scope.project.organization_id, X.project_id == scope.project.id,
                           X.review.not_in(["excluded", "merged"]))
    outcome = {}
    for feature_id, status, flaky, n in db.execute(scope.tests(S.feature_id, E.status, E.flaky, func.count()).group_by(
            S.feature_id, E.status, E.flaky)):
        key = "flaky" if flaky else status if status in ("passed", "failed") else "other"
        outcome.setdefault(feature_id, {}).setdefault(key, 0)
        outcome[feature_id][key] += n
    scenarios = dict(db.execute(select(S.feature_id, func.count()).where(
        S.project_id == scope.project.id, S.state.not_in(["disabled", "archived"])).group_by(S.feature_id)).all())
    rows = []
    for f in db.scalars(mine.order_by(X.name, X.id).limit(MAX_ROWS)):
        got = outcome.get(f.id, {})
        rows.append({
            "name": f.name, "risk": f.risk, "status": _words(f.status), "sources": ", ".join(f.sources),
            "confidence": f.confidence, "scenarios": scenarios.get(f.id, 0), "passed": got.get("passed", 0),
            "failed": got.get("failed", 0), "flaky": got.get("flaky", 0),
            "basis": INFERRED if f.status in ("inferred", "needs_validation") else MEASURED})
    everything = set(db.scalars(mine.with_only_columns(X.id)))
    tested = {k for k, v in outcome.items() if v.get("passed") or v.get("failed")} & everything
    totals = Section("totals", "Features")
    totals.figure("discovered", "Discovered features", len(everything))
    totals.figure("tested", "Tested in this period", len(tested))
    totals.figure("untested", "Not tested in this period", len(everything) - len(tested))
    return [totals, _coverage(_latest(db, scope)), Section("features", "All features", note=(
        "Basis is about the feature itself: measured means it was seen in the running application, inferred means it was "
        "read from source code or a specification. The result columns are always counted.")).table(
        {"name": "Feature", "risk": "Risk", "status": "Status", "sources": "Found in", "confidence": "Confidence",
         "scenarios": "Scenarios", "passed": "Passed", "failed": "Failed", "flaky": "Flaky"}, rows, len(everything))]


def execution(db: Session, scope: Scope) -> list[Section]:
    by_category: dict[str, dict[str, int]] = {}
    for category, status, flaky, n in db.execute(scope.tests(S.category, E.status, E.flaky, func.count()).group_by(
            S.category, E.status, E.flaky)):
        row = by_category.setdefault(category, dict.fromkeys(["passed", "failed", "flaky", "skipped", "not_evaluated"], 0))
        row["flaky" if flaky else status if status in ("passed", "failed", "skipped") else "not_evaluated"] += n
    outcome = {"passed": "Passed", "failed": "Failed", "flaky": "Flaky", "skipped": "Skipped",
               "not_evaluated": "Not evaluated"}
    names = dict(db.execute(select(m.Environment.id, m.Environment.name).where(
        m.Environment.project_id == scope.project.id)).all())
    runs = [{
        "id": r.id, "kind": r.kind, "status": r.status, "environment": names.get(r.environment_id, ""), "branch": r.branch,
        "commit_sha": (r.commit_sha or "")[:12], "finished_at": r.finished_at,
        "minutes": round((r.finished_at - r.started_at).total_seconds() / 60, 1) if r.started_at else None,
        "passed": (n := r.summary.get("executions", {})).get("passed"), "failed": n.get("failed"), "flaky": n.get("flaky"),
        "gate": {True: "passed", False: "failed"}.get(r.gate.get("passed"), "not evaluated"),
    } for r in db.scalars(scope.runs().order_by(R.finished_at.desc()).limit(MAX_ROWS))]
    bad = scope.tests(E, S.title, S.category).where(or_(E.flaky, E.status.not_in(["passed", "skipped"])))
    failures = [{
        "run_id": e.run_id, "scenario": title, "category": category, "status": "flaky" if e.flaky else e.status,
        "reason": _words(e.failure_classification), "summary": (e.result or {}).get("summary", ""),
    } for e, title, category in db.execute(bad.order_by(E.id.desc()).limit(MAX_ROWS))]
    return [
        _results(db, scope),
        Section("categories", "Results by category").table(
            {"category": "Category"} | outcome, [{"category": _words(k), **v} for k, v in sorted(by_category.items())]),
        Section("runs", "Runs").table(
            {"id": "Run", "kind": "Kind", "status": "Status", "environment": "Environment", "branch": "Branch",
             "commit_sha": "Commit", "finished_at": "Finished", "minutes": "Minutes", "passed": "Passed", "failed": "Failed",
             "flaky": "Flaky", "gate": "Quality gate"}, runs, _count(db, scope.runs(R.id))),
        Section("not_passed", "Scenarios that did not pass").table(
            {"run_id": "Run", "scenario": "Scenario", "category": "Category", "status": "Result", "reason": "Failure type",
             "summary": "Detail"}, failures, _count(db, scope.tests(E.id).where(
                 or_(E.flaky, E.status.not_in(["passed", "skipped"]))))),
    ]


def defects(db: Session, scope: Scope) -> list[Section]:
    not_defects = ("flaky_test", "infrastructure_failure", "environment_failure", "improvement", "expected_behavior")
    kinds = Section("types", "Defects by type").table({"classification": "Type", "open": "Open", "all": "Reported"}, [
        {"classification": _words(c), "open": n_open, "all": n} for c, n, n_open in db.execute(
            scope.findings(F.classification, func.count(), func.count().filter(F.status.in_(OPEN), counted())).where(
                F.classification.not_in(not_defects)).group_by(F.classification).order_by(F.classification))])
    return [*_finding_tables(db, scope, "Defects", F.classification.not_in(not_defects)), kinds]


def _checks(db: Session, scope: Scope, names: tuple[str, ...]) -> list[dict[str, Any]]:
    """The newest result of each check in the period."""
    out = {}
    for run in db.scalars(scope.runs().where(R.summary.has_key("checks")).order_by(R.finished_at.desc()).limit(200)):
        for name, state in run.summary["checks"].items():
            if name in names and name not in out:
                out[name] = {"check": name, "run": run, **state}
    return list(out.values())


def security(db: Session, scope: Scope) -> list[Section]:
    checks = Section("checks", "Code and dependency checks", note="The newest result of each check in this period.").table(
        {"check": "Check", "status": "Status", "findings": "Findings", "reason": "Detail", "finished_at": "Finished"},
        [{"check": {"rules": "Source code rules", "dependencies": "Known vulnerable packages"}[c["check"]],
          "status": c["status"], "findings": c.get("findings"), "reason": c.get("reason", ""),
          "finished_at": c["run"].finished_at} for c in _checks(db, scope, ("rules", "dependencies"))])
    rule = F.source_refs[0].has_key("rule")
    return [
        *_finding_tables(db, scope, "Security findings", or_(
            F.classification == "security_vulnerability", rule, *(F.key.like(k) for k in SECURITY_KEYS))),
        _results(db, scope, "Security, permission and session tests", S.category.in_(["security", "authorization", "session"])),
        checks,
    ]


def performance(db: Session, scope: Scope) -> list[Section]:
    pages: dict[str, dict[str, Any]] = {}
    for run in db.scalars(scope.runs().where(R.summary.has_key("page_metrics")).order_by(R.finished_at.desc()).limit(200)):
        for route, v in run.summary["page_metrics"].items():
            if "ttfb_ms" in v and route not in pages:
                pages[route] = {"route": route, "run_id": run.id, **{
                    k: round(x, 3 if k == "cls" else 0) if isinstance(x, (int, float)) else None for k, x in v.items()
                    if k in ("ttfb_ms", "fcp_ms", "lcp_ms", "cls", "long_task_ms", "load_ms", "requests", "transfer_bytes")}}
    out = [Section("pages", "Page speed", note=(
        "One visit per page by an automated browser in the newest run that measured it, not the experience of real users. "
        "INP needs real input and is not measured.")).table(
        {"route": "Page", "ttfb_ms": "First byte, ms", "fcp_ms": "First paint, ms", "lcp_ms": "Largest paint, ms",
         "cls": "Layout shift", "long_task_ms": "Long tasks, ms", "load_ms": "Load, ms", "requests": "Requests",
         "transfer_bytes": "Bytes", "run_id": "Run"},
        sorted(pages.values(), key=lambda p: -(p.get("lcp_ms") or 0)))]
    for c in _checks(db, scope, ("load",)):
        found = c.get("metrics") or {}
        s = Section("load", "Newest load test", note=" ".join([c.get("reason") or "", *found.get("notes", [])]).strip())
        if found:
            total = found["total"]
            s.figure("profile", "Profile", found["profile"])
            s.figure("users", "Simulated users", found["users"])
            s.figure("seconds", "Duration", found["seconds"], "s")
            s.figure("requests", "Requests", total["requests"])
            s.figure("error_rate", "Failed requests", round(100 * total["error_rate"], 2), "%")
        numbers = ("requests", "errors", "p50_ms", "p95_ms", "p99_ms")
        out.append(s.table({"part": "Part", "name": "Name", "requests": "Requests", "errors": "Failed", "p50_ms": "p50, ms",
                            "p95_ms": "p95, ms", "p99_ms": "p99, ms"}, [
            {"part": part, "name": name} | {k: v.get(k) for k in numbers}
            for part, group in (("Stage", "stages"), ("Request", "requests")) for name, v in found.get(group, {}).items()]))
    return [*out, *_finding_tables(db, scope, "Performance findings", F.classification == "performance_degradation")]


def visual(db: Session, scope: Scope) -> list[Section]:
    B = m.VisualBaseline
    baselines = Section("baselines", "Approved baselines")
    q = select(func.count()).select_from(B).where(B.project_id == scope.project.id)
    baselines.figure("baselines", "Approved baseline images today",
                     db.scalar(q.where(B.environment_id == scope.environment_id) if scope.environment_id else q))
    pages: dict[tuple[str, str], dict[str, Any]] = {}
    for run in db.scalars(scope.runs().where(R.summary.has_key("page_metrics")).order_by(R.finished_at.desc()).limit(200)):
        for route, v in run.summary["page_metrics"].items():
            for k, share in v.items():
                if k.startswith("visual_change_"):
                    view = k.removeprefix("visual_change_")
                    pages.setdefault((route, view), {"route": route, "viewport": view, "changed": round(100 * share, 2),
                                                     "run_id": run.id})
    return [baselines, Section("comparisons", "Comparison with the baselines", note=(
        "The newest comparison of each page. Pages without a baseline are not listed, because nothing could be compared.")).table(
        {"route": "Page", "viewport": "Screen size", "changed": "Changed, % of the image", "run_id": "Run"},
        sorted(pages.values(), key=lambda p: -p["changed"])),
        *_finding_tables(db, scope, "Visual findings", F.classification == "visual_defect")]


def accessibility(db: Session, scope: Scope) -> list[Section]:
    groups: dict[str, dict[str, Any]] = {}
    where = F.classification == "accessibility_defect"
    for key, severity, status, title in db.execute(scope.findings(F.key, F.severity, F.status, F.title).where(where)):
        parts = key.split(":")
        rule = parts[-1] if key.startswith("obs:axe_violation:") else "from scenarios"
        g = groups.setdefault(rule, {"rule": rule, "example": title, "severity": severity, "open": 0, "all": 0})
        g["all"] += 1
        g["open"] += status in OPEN
        g["severity"] = min(g["severity"], severity, key=lambda x: _RANK.get(x, 9))
    return [
        Section("rules", "Problems by rule", note=(
            "Found by automated rules (axe-core) and by keyboard and focus scenarios. Automated checks find only part of all "
            "accessibility problems, so an empty table does not show that the application is accessible.")).table(
            {"rule": "Rule", "example": "Example", "severity": "Severity", "open": "Open", "all": "Reported"},
            sorted(groups.values(), key=lambda g: (_RANK.get(g["severity"], 9), -g["open"]))),
        _results(db, scope, "Accessibility tests", S.category == "accessibility"),
        *_finding_tables(db, scope, "Accessibility findings", where)]


def release(db: Session, scope: Scope) -> list[Section]:
    run = _latest(db, scope)
    gate = Section("gate", "Quality gate of the latest test run", note=(
        "The rules are the project's own. There is no overall score: a release needs a person's decision." if run else
        "No test run ended in this period, so nothing can be said about a release."))
    passed = run.gate.get("passed") if run else None
    gate.figure("gate", "Quality gate", {True: "passed", False: "failed"}.get(passed, "not evaluated"))
    if run:
        gate.figure("run_id", "Run", run.id)
        gate.figure("run_status", "Run status", run.status)
        gate.figure("commit_sha", "Commit", run.commit_sha or "not known")
        gate.figure("application_version", "Application version", run.application_version or "not known")
        gate.figure("finished_at", "Finished", run.finished_at)
    gate.table({"rule": "Rule", "result": "Result", "detail": "Detail"}, [
        {"rule": g["description"], "result": "passed" if g["passed"] else "failed", "detail": g["detail"]}
        for g in (run.gate.get("rules", []) if run else [])])

    P = m.RepairProposal
    blocking = select(F).where(F.organization_id == scope.project.organization_id, F.project_id == scope.project.id,
                               F.status.in_(OPEN), F.severity.in_(["critical", "high"]), counted())
    risks = Section("risks", "Open critical and high findings", note="All of the project's, also from before this period.")
    known = list(db.scalars(blocking.order_by(_BY_SEVERITY, F.id).limit(MAX_ROWS)))
    risks.table({"id": "ID", "title": "Finding", "classification": "Type", "severity": "Severity", "confidence": "Confidence",
                 "confirmed": "Confirmed"}, [
        {"id": f.id, "title": f.title, "classification": _words(f.classification), "severity": f.severity,
         "confidence": f.confidence, "confirmed": f.classification in CONFIRMED, "basis": _basis(f)} for f in known],
        _count(db, blocking))

    unknown = Section("not_evaluated", "Not known", note="These parts have no result. Do not read them as passed.")
    changes = Section("regression", "Compared with the run before")
    if run:
        n = run.summary.get("executions", {})
        unknown.figure("scenarios", "Scenarios that could not be evaluated", n.get("not_evaluated", 0))
        unknown.figure("flaky", "Flaky scenarios", n.get("flaky", 0))
        rows = [{"scenario": t, "category": _words(c), "result": e.status} for e, t, c in db.execute(
            select(E, S.title, S.category).join(S, S.id == E.scenario_id).where(
                E.run_id == run.id, E.purpose == "test", E.status.not_in(["passed", "failed", "skipped"])).limit(MAX_ROWS))]
        rows += [{"scenario": p, "category": "run", "result": "incomplete"} for p in run.summary.get("problems", [])]
        unknown.table({"scenario": "Scenario or problem", "category": "Category", "result": "Result"}, rows)
        result = db.scalar(select(m.RegressionResult).where(m.RegressionResult.run_id == run.id))
        if result is None or result.baseline_run_id is None:
            changes.note = "There is no earlier comparable run."
        else:
            ids = {*result.newly_failing, *result.newly_passing, *result.still_failing}
            titles = dict(db.execute(select(S.id, S.title).where(S.id.in_(ids))).all())
            changes.table({"scenario": "Scenario", "change": "Change"}, [
                {"scenario": titles.get(i, i), "change": label} for label, group in (
                    ("fails now, passed before", result.newly_failing), ("still fails", result.still_failing),
                    ("passes now, failed before", result.newly_passing)) for i in group])
    waiting = Section("repairs", "Repairs that are not merged")
    waiting.figure("repairs", "Repair proposals without a decision or merge", db.scalar(select(func.count()).select_from(P).where(
        P.project_id == scope.project.id, P.status.not_in(["merged", "closed", "rejected"]))))
    return [gate, risks, _coverage(run), changes, unknown, waiting]


def repairs(db: Session, scope: Scope) -> list[Section]:
    P, X = m.RepairProposal, m.RepairExecution
    q = select(P, F.title, F.severity, F.status).join(F, F.id == P.finding_id).where(
        P.organization_id == scope.project.organization_id, P.project_id == scope.project.id,
        P.created_at >= scope.start, P.created_at < scope.end)
    if scope.severity:
        q = q.where(F.severity == scope.severity)
    found = db.execute(q.order_by(P.id.desc()).limit(MAX_ROWS)).all()
    last: dict[str, m.RepairExecution] = {}
    for x in db.scalars(select(X).where(X.proposal_id.in_([p.id for p, *_ in found])).order_by(X.id)):
        last[x.proposal_id] = x
    sub = q.with_only_columns(P.status.label("status")).subquery()
    counts = dict(db.execute(select(sub.c.status, func.count()).group_by(sub.c.status)).all())
    totals = Section("totals", "Repair proposals")
    totals.figure("proposed", "Proposed", sum(counts.values()))
    totals.figure("merged", "Merged", counts.get("merged", 0))
    totals.figure("rejected", "Rejected or closed", counts.get("rejected", 0) + counts.get("closed", 0))
    totals.figure("failed", "Failed verification", counts.get("verification_failed", 0))
    checks, plans = [], []
    for p, title, severity, finding_status in found:
        result = last[p.id].result if p.id in last else {}
        replay = result.get("replay") or {}
        checks.append({
            "id": p.id, "finding": title, "severity": severity, "status": _words(p.status),
            "patch_applied": result.get("patch_applied"), "fixed_tests": len(result["fixed"]) if "fixed" in result else None,
            "new_failures": len(result["new_failures"]) if "new_failures" in result else None,
            "replay": replay.get("status") or "not repeated", "finding_status": _words(finding_status),
            "pull_request": p.pull_request_url or ""})
        plans.append({"id": p.id, "finding": title, "author": "model" if p.author == "llm" else "person",
                      "strategy": p.strategy, "confidence": p.confidence,
                      "warnings": "; ".join(str(w.get("message", w) if isinstance(w, dict) else w) for w in p.warnings)})
    total = sum(counts.values())
    return [totals, Section("verification", "Verification", note=(
        "Recorded in the sandbox. 'Not repeated' means the original failure was not tested on the patched code.")).table(
        {"id": "Proposal", "finding": "Finding", "severity": "Severity", "status": "Status", "patch_applied": "Patch applies",
         "fixed_tests": "Tests fixed", "new_failures": "New failures", "replay": "Original failure on the patch",
         "finding_status": "Finding now", "pull_request": "Pull request"}, checks, total),
        Section("proposals", "What was proposed", INFERRED, "The proposed change is an opinion of its author until it is verified.").table(
        {"id": "Proposal", "finding": "Finding", "author": "Author", "strategy": "Idea", "confidence": "Confidence",
         "warnings": "Warnings"}, plans, total)]


@dataclass(frozen=True)
class Kind:
    title: str
    build: Callable[[Session, Scope], list[Section]]


KINDS = {
    "features": Kind("Feature coverage", features), "execution": Kind("Test execution", execution),
    "defects": Kind("Defects", defects), "security": Kind("Security", security),
    "performance": Kind("Performance", performance), "visual": Kind("Visual changes", visual),
    "accessibility": Kind("Accessibility", accessibility), "release": Kind("Release readiness", release),
    "repairs": Kind("Repairs", repairs),
}
LIMITS = [
    "Results cover only what OmniQA discovered and tested. Anything that was not discovered is not in these numbers.",
    "Measured: recorded by a test, a trace or a counter. Inferred: concluded from source code, from correlation or by a model.",
]


def _document(kind: str, title: str, scope: dict[str, Any], start: datetime, end: datetime,
              sections: list[Section]) -> dict[str, Any]:
    return {"schema_version": "1.0", "kind": kind, "title": title, "scope": scope, "generated_at": m.now(),
            "period": {"from": start, "to": end}, "sections": [vars(s) for s in sections], "limits": LIMITS}


def project_report(db: Session, kind: str, scope: Scope) -> dict[str, Any]:
    k = KINDS[kind]
    return _document(kind, f"{scope.project.name}: {k.title.lower()}", scope.dump(), scope.start, scope.end, k.build(db, scope))


# ---------------------------------------------------------------- organization
def quality_report(db: Session, org: m.Organization, start: datetime, end: datetime,
                   workspace_id: str | None = None) -> dict[str, Any]:
    P = m.Project
    q = select(P).where(P.organization_id == org.id, P.archived_at.is_(None))
    if workspace_id:
        q = q.where(P.workspace_id == workspace_id)
    projects = list(db.scalars(q.order_by(P.name, P.id).limit(MAX_ROWS)))
    total, ids = _count(db, q), [p.id for p in projects]
    in_period = and_(R.organization_id == org.id, R.project_id.in_(ids), R.status.in_(TERMINAL_RUN),
                     R.finished_at >= start, R.finished_at < end)
    latest = {r.project_id: r for r in db.scalars(select(R).where(in_period, R.kind.not_in(NOT_TEST_RUNS)).distinct(
        R.project_id).order_by(R.project_id, R.finished_at.desc()))}
    runs = dict(db.execute(select(R.project_id, func.count()).where(in_period).group_by(R.project_id)).all())
    results = {}
    for project_id, status, flaky, n in db.execute(select(E.project_id, E.status, E.flaky, func.count()).join(
            R, R.id == E.run_id).where(in_period, E.purpose == "test").group_by(E.project_id, E.status, E.flaky)):
        key = "flaky" if flaky else status if status in ("passed", "failed") else "not_evaluated"
        results.setdefault(project_id, {}).setdefault(key, 0)
        results[project_id][key] += n
    risks: dict[str, dict[str, int]] = {}
    for project_id, severity, n in db.execute(select(F.project_id, F.severity, func.count()).where(
            F.organization_id == org.id, F.project_id.in_(ids), F.status.in_(OPEN), F.classification.in_(CONFIRMED), counted()).group_by(
            F.project_id, F.severity)):
        risks.setdefault(project_id, {})[severity] = n

    summary = Section("summary", "Summary")
    summary.figure("projects", "Projects", total)
    summary.figure("without_runs", "Projects without a test run in this period", sum(p.id not in latest for p in projects))
    for value, label in ((True, "passed"), (False, "failed")):
        summary.figure(f"gate_{label}", f"Latest quality gate {label}",
                       sum(r.gate.get("passed") is value for r in latest.values()))
    summary.figure("open_critical", "Open confirmed critical defects", sum(r.get("critical", 0) for r in risks.values()))
    summary.figure("open_high", "Open confirmed high defects", sum(r.get("high", 0) for r in risks.values()))

    status, covered = [], []
    for p in projects:
        run, r, got = latest.get(p.id), risks.get(p.id, {}), results.get(p.id, {})
        status.append({
            "project": p.name, "runs": runs.get(p.id, 0),
            "gate": {True: "passed", False: "failed"}.get(run.gate.get("passed") if run else None, "not evaluated"),
            "critical": r.get("critical", 0), "high": r.get("high", 0), "medium": r.get("medium", 0),
            "passed": got.get("passed", 0), "failed": got.get("failed", 0), "flaky": got.get("flaky", 0),
            "not_evaluated": got.get("not_evaluated", 0), "last_run": run.finished_at if run else None})
        c = run.summary.get("coverage", {}) if run else {}
        covered.append({"project": p.name} | {k: (c.get(k) or {}).get("percent") for k in COVERAGE})
    sections = [
        summary,
        Section("projects", "Projects", note="Defects are confirmed ones that are open today. Test results are counted over the period.").table(
            {"project": "Project", "gate": "Latest quality gate", "critical": "Critical", "high": "High", "medium": "Medium",
             "runs": "Runs", "passed": "Passed", "failed": "Failed", "flaky": "Flaky", "not_evaluated": "Not evaluated",
             "last_run": "Latest run"}, status, total),
        Section("coverage", "Coverage of each project's latest test run", note=(
            "Four separate measurements in percent. They cannot be added or averaged. Empty means not measured.")).table(
            {"project": "Project"} | {k: v[0] for k, v in COVERAGE.items()}, covered, total),
    ]
    scope = {"organization_id": org.id, "organization": org.name} | ({"workspace_id": workspace_id} if workspace_id else {})
    return _document("quality", f"{org.name}: quality", scope, start, end, sections)
