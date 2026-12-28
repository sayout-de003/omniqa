"""Run reports. Numbers come from stored executions only; nothing is estimated.

Feature, scenario, execution and source coverage are four measurements and are never merged into one."""

import csv
import io
import re
from typing import Any
from urllib.parse import quote
from xml.etree import ElementTree as ET  # noqa: S405 - only writes XML

from jinja2 import Environment as Jinja
from omniqa_contracts.discovery import AnalysisBundle
from omniqa_contracts.enums import EvidenceType
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db import models as m
from ..evidence.service import read_bytes

SEVERITIES = ["critical", "high", "medium", "low", "info"]
OPEN = ("open", "triaged")


def _ratio(done: int, total: int) -> dict[str, Any]:
    return {"covered": done, "total": total, "percent": round(100 * done / total, 1) if total else None}


def _tests(db: Session, run: m.TestRun) -> list[tuple[m.ScenarioExecution, m.Scenario]]:
    E, S = m.ScenarioExecution, m.Scenario
    return [tuple(r) for r in db.execute(select(E, S).join(S, S.id == E.scenario_id).where(
        E.run_id == run.id, E.purpose == "test").order_by(S.priority, E.id))]


def count(executions: list[m.ScenarioExecution]) -> dict[str, int]:
    """A flaky scenario counts as neither passed nor failed. Blocked and cancelled ones were not evaluated."""
    out = dict.fromkeys(["passed", "failed", "flaky", "blocked", "skipped", "cancelled"], 0)
    for e in executions:
        if e.flaky:
            out["flaky"] += 1
        else:
            # A run can only end with queued or running executions if something went wrong.
            out[e.status if e.status in out else "blocked"] += 1
    out["total"] = len(executions)
    out["evaluated"] = out["passed"] + out["failed"] + out["flaky"]
    out["not_evaluated"] = out["blocked"] + out["cancelled"]
    return out


def summarize(db: Session, run: m.TestRun) -> dict[str, Any]:
    F = m.Finding
    from ..defect_intelligence.counting import counts

    findings = list(db.scalars(select(F).where(F.last_run_id == run.id)))
    return {
        "executions": count([e for e, _ in _tests(db, run)]),
        "findings": {
            "seen": len(findings), "new": sum(f.first_run_id == run.id for f in findings),
            "open_by_severity": {s: sum(f.severity == s and f.status in OPEN and counts(f) for f in findings) for s in SEVERITIES},
        },
        "coverage": coverage(db, run),
    }


def _shape(path: str) -> str:
    """/items/{id}, /items/:id, /items/<int:id> -> /items/{}"""
    path = "/" + path.split("?")[0].strip("/")
    return re.sub(r"\{[^/]*\}|<[^/]*>|(?<=/):[^/]+|\[[^/]*\]", "{}", path)


def coverage(db: Session, run: m.TestRun) -> dict[str, Any]:
    F, S = m.Feature, m.Scenario
    tests = _tests(db, run)
    evaluated = [(e, s) for e, s in tests if e.status in ("passed", "failed")]
    features = set(db.scalars(select(F.id).where(F.project_id == run.project_id, F.review.not_in(["excluded", "merged"]))))
    scenarios = db.scalar(select(func.count()).select_from(S).where(
        S.project_id == run.project_id, S.state.not_in(["disabled", "archived"])))
    return {
        "features": _ratio(len(features & {s.feature_id for _, s in evaluated}), len(features)),
        "scenarios": _ratio(len({s.id for _, s in evaluated}), scenarios or 0),
        "execution": _ratio(len(evaluated), len(tests)),
        "source": _source_coverage(db, run, [e for e, _ in tests]),
    }


def _source_coverage(db: Session, run: m.TestRun, executions: list[m.ScenarioExecution]) -> dict[str, Any]:
    """Backend routes in the code that received at least one request in this run. Not line coverage."""
    out: dict[str, Any] = {"measure": "backend_routes_requested", "line_coverage": None}
    if not run.repository_id:
        return out | _ratio(0, 0) | {"note": "No repository is connected."}
    A = m.RepositorySnapshot
    snap = db.scalar(select(A).where(A.repository_id == run.repository_id).order_by(
        (A.commit_sha == run.commit_sha).desc().nulls_last(), A.id.desc()).limit(1))
    if snap is None or not snap.bundle_evidence_id or db.get(m.EvidenceAsset, snap.bundle_evidence_id) is None:
        return out | _ratio(0, 0) | {"note": "The repository has not been analyzed."}
    bundle = AnalysisBundle.model_validate_json(read_bytes(db, snap.bundle_evidence_id))
    routes = {(r.method or "GET", _shape(r.path)) for r in bundle.routes if r.kind == "backend"}
    seen = {(q.get("method", "GET"), _shape(q.get("route", ""))) for e in executions
            for q in (e.result or {}).get("requests", [])}
    from ...workflows.activities import latest_discovery

    discovery = latest_discovery(db, run)
    if discovery and db.scalar(select(func.count()).select_from(m.EvidenceAsset).where(
            m.EvidenceAsset.run_id == run.id, m.EvidenceAsset.type == EvidenceType.DISCOVERY_BUNDLE)):
        seen |= {(q.method, _shape(q.route)) for q in discovery.requests}
    return out | _ratio(len(routes & seen), len(routes)) | {
        "commit_sha": snap.commit_sha, "not_requested": sorted(f"{method} {path}" for method, path in routes - seen)[:200]}


def _finding(f: m.Finding, evidence: list[str]) -> dict[str, Any]:
    keys = ["id", "title", "description", "classification", "severity", "confidence", "evidence_level", "status",
            "feature_id", "scenario_id", "environment_id", "application_version", "commit_sha", "page_url", "expected",
            "actual", "reproduction", "reproduced_count", "attempted_count", "source_refs", "root_cause", "remediation", "dimension", "impact",
            "verification"]
    return {k: getattr(f, k) for k in keys} | {"evidence_ids": evidence}


def build_report(db: Session, run: m.TestRun, status: str | None = None) -> dict[str, Any]:
    F, FE = m.Finding, m.FindingEvidence
    project = db.get_one(m.Project, run.project_id)
    env = db.get_one(m.Environment, run.environment_id)
    findings = sorted(db.scalars(select(F).where(F.last_run_id == run.id)),
                      key=lambda f: (SEVERITIES.index(f.severity) if f.severity in SEVERITIES else 9, f.id))
    links: dict[str, list[str]] = {}
    for finding_id, evidence_id in db.execute(select(FE.finding_id, FE.evidence_id).where(
            FE.finding_id.in_([f.id for f in findings]))):
        links.setdefault(finding_id, []).append(evidence_id)
    regression = db.scalar(select(m.RegressionResult).where(m.RegressionResult.run_id == run.id))
    from ..quality.service import for_run
    from ..quality.service import summary as quality_summary

    assessed = for_run(db, run.id)
    F_ = m.Feature
    tested = {s.feature_id for e, s in _tests(db, run) if e.status in ("passed", "failed")}
    gaps = [{"id": f.id, "name": f.name, "status": f.status} for f in db.scalars(select(F_).where(
        F_.project_id == run.project_id, F_.review.not_in(["excluded", "merged"])).order_by(F_.name)) if f.id not in tested]
    return {
        "schema_version": "1.0",
        "run": {k: getattr(run, k) for k in ("id", "kind", "trigger", "commit_sha", "branch", "pull_request",
                                             "application_version", "trace_id", "started_at", "finished_at")}
        | {"status": status or run.status, "project": project.name, "environment": env.name, "base_url": env.base_url},
        "summary": {**run.summary, **summarize(db, run)},
        "gate": run.gate,
        "quality": quality_summary(assessed) if assessed else None,
        "executions": [{
            "id": e.id, "scenario_id": s.id, "title": s.title, "category": s.category, "priority": s.priority,
            "status": e.status, "flaky": e.flaky, "quarantined": s.quarantined,
            "failure_classification": e.failure_classification, "summary": (e.result or {}).get("summary", ""),
            "duration_seconds": (e.finished_at - e.started_at).total_seconds() if e.started_at and e.finished_at else None,
        } for e, s in _tests(db, run)],
        "findings": [_finding(f, links.get(f.id, [])) for f in findings],
        "regression": {k: getattr(regression, k) for k in ("baseline_run_id", "newly_failing", "newly_passing",
                                                           "still_failing")} if regression else None,
        "untested_features": gaps,
        "limits": "Results cover only what is listed here. Features that were not discovered are not in these numbers.",
    }


# ---------------------------------------------------------------- formats
def _cell(v: Any) -> str:
    """Spreadsheets run cells that start with these characters as formulas."""
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


def to_csv(r: dict[str, Any]) -> str:
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["type", "id", "title", "category", "status", "severity", "confidence", "detail", "basis"])
    for e in r["executions"]:
        w.writerow(map(_cell, ["execution", e["id"], e["title"], e["category"], "flaky" if e["flaky"] else e["status"],
                               "", "", e["summary"], "measured"]))
    for f in r["findings"]:
        w.writerow(map(_cell, ["finding", f["id"], f["title"], f["classification"], f["status"], f["severity"],
                               f["confidence"], f["actual"], _basis(f)]))
    return out.getvalue()


def _basis(f: dict[str, Any]) -> str:
    """Correlation and models conclude; assertions and runtime signals measure."""
    return "measured" if f["evidence_level"] in ("deterministic", "runtime") else "inferred"


def _xml(s: Any) -> str:
    return re.sub(r"[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]", "", str(s or ""))


def to_junit(r: dict[str, Any]) -> str:
    """Flaky and quarantined scenarios are reported as skipped with the reason, never as passed."""
    cases = r["executions"]
    kinds = []
    for e in cases:
        kinds.append("skipped" if e["flaky"] or e["quarantined"] or e["status"] in ("skipped", "cancelled")
                     else {"passed": None, "failed": "failure"}.get(e["status"], "error"))
    suite = ET.Element("testsuite", name=_xml(f"{r['run']['project']} ({r['run']['environment']})"), tests=str(len(cases)),
                       failures=str(kinds.count("failure")), errors=str(kinds.count("error")),
                       skipped=str(kinds.count("skipped")))
    for e, kind in zip(cases, kinds, strict=True):
        case = ET.SubElement(suite, "testcase", name=_xml(e["title"]), classname=f"omniqa.{e['category']}",
                             time=f"{e['duration_seconds'] or 0:.3f}")
        if kind:
            prefix = "Flaky: " if e["flaky"] else "Quarantined: " if e["quarantined"] else ""
            ET.SubElement(case, kind, message=_xml(prefix + (e["summary"] or e["status"]))[:1000])
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(suite, encoding="unicode")


def to_sarif(r: dict[str, Any]) -> dict[str, Any]:
    level = {"critical": "error", "high": "error", "medium": "warning"}
    results = []
    for f in r["findings"]:
        if f["status"] == "dismissed" or (f.get("verification") or {}).get("verdict") == "rejected":
            continue
        result: dict[str, Any] = {
            # A check names its own rule; code scanning tools group and suppress results by it.
            "ruleId": next((s["rule"] for s in f["source_refs"] if s.get("rule")), f["classification"]), "level": level.get(f["severity"], "note"),
            "message": {"text": f["title"] + (f"\n{f['description']}" if f["description"] else "")},
            "partialFingerprints": {"omniqaFindingId": f["id"]},
            "properties": {k: f[k] for k in ("severity", "confidence", "evidence_level", "page_url")},
        }
        locations = [{"physicalLocation": {
            "artifactLocation": {"uri": quote(s["path"])}, "region": {"startLine": max(1, s.get("line_start") or 1)}}}
            for s in f["source_refs"] if s.get("path")]
        if locations:
            result["locations"] = locations[:1]
            result["relatedLocations"] = locations[1:]
        results.append(result)
    return {"$schema": "https://json.schemastore.org/sarif-2.1.0.json", "version": "2.1.0", "runs": [{
        "tool": {"driver": {"name": "OmniQA", "rules": [{"id": i} for i in sorted({x["ruleId"] for x in results})]}},
        "results": results}]}


_HTML = Jinja(autoescape=True, trim_blocks=True, lstrip_blocks=True).from_string("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{{ r.run.project }} test report</title><style>
body{font:15px/1.5 system-ui,sans-serif;color:#1c2024;max-width:60rem;margin:2rem auto;padding:0 1rem}
h1{font-size:1.6rem}h2{font-size:1.2rem;margin-top:2rem}table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:.4rem .6rem;border-bottom:1px solid #d9dce0;vertical-align:top}
article{border:1px solid #d9dce0;border-radius:6px;padding:1rem;margin:1rem 0;break-inside:avoid}
.b{display:inline-block;font-size:.8rem;font-weight:400;padding:0 .4rem;border:1px solid #1c2024;border-radius:3px}
.b.inferred{border-style:dashed;font-style:italic;background:#fff4d6}.i{border-left:3px dashed #b98900;padding-left:.7rem}
article h3{margin:0 0 .3rem;font-size:1.05rem}.m{color:#5b6470}pre{white-space:pre-wrap;overflow-wrap:anywhere}
</style></head><body>
{% macro cov(name, c) %}<tr><th scope="row">{{ name }}</th><td>{% if c.percent is none %}Not measured
{%- if c.note %}. {{ c.note }}{% endif %}{% else %}{{ c.covered }} of {{ c.total }} ({{ c.percent }}%){% endif %}</td></tr>{% endmacro %}
{% macro badge(b) %}<span class="b {{ b }}">{{ b|capitalize }}</span>{% endmacro %}
<h1>{{ r.run.project }} test report</h1>
<p class="m">{{ r.run.environment }}, {{ r.run.base_url }}. Status: {{ r.run.status }}.
{% if r.run.commit_sha %}Commit {{ r.run.commit_sha[:12] }}.{% endif %} Finished {{ r.run.finished_at or "not yet" }}.</p>
{% set n = r.summary.executions %}
<h2>Results {{ badge("measured") }}</h2><p>{{ n.passed }} passed, {{ n.failed }} failed, {{ n.flaky }} flaky, {{ n.skipped }} skipped,
{{ n.not_evaluated }} not evaluated.</p>
{% if r.summary.problems %}<ul>{% for p in r.summary.problems %}<li>{{ p }}</li>{% endfor %}</ul>{% endif %}
{% if r.gate.rules %}<h2>Quality gate: {{ "passed" if r.gate.passed else "failed" }}</h2><table>
{% for g in r.gate.rules %}<tr><td>{{ "Pass" if g.passed else "Fail" }}</td><td>{{ g.description }}</td><td>{{ g.detail }}</td></tr>
{% endfor %}</table>{% endif %}
{% if r.quality %}{% set q = r.quality %}<h2>Quality {{ badge("inferred") }}</h2>
<p>{% if q.index is none %}No quality index. {% else %}Quality index {{ q.index }} of 100. {% endif %}{{ q.scores.note }}
Tested {{ (q.coverage * 100)|round|int }}% of what the index looks at. What was not tested adds nothing to it.</p>
<p>{% for k, label in (("technical", "Technical correctness"), ("business", "Business correctness"), ("user_experience", "User experience")) %}
{% set s = q.scores[k] or {} %}{{ label }}: {% if s.score is number %}{{ s.score }}{% else %}not enough tested{% endif %}. {% endfor %}</p>
<table><tr><th>Area</th><th>Status</th><th>Score</th><th>Tested</th><th>Why</th></tr>
{% for d in q.dimensions %}<tr><td>{{ d.name }}</td><td>{{ d.status|replace("_", " ") }}</td><td>{{ "none" if d.score is none else d.score }}</td>
<td>{{ (d.coverage * 100)|round|int }}%</td><td>{{ d.reasons|join(" ") }}</td></tr>{% endfor %}</table>
<h2>Ready: {{ {true: "yes", false: "no"}.get(q.readiness.ready, "not known") }}</h2><table>
{% for g in q.readiness.rules %}<tr><td>{{ g.result|capitalize }}</td><td>{{ g.description }}</td><td>{{ g.detail }}</td></tr>
{% endfor %}</table><p class="m">The weights of the index are a judgement. They are not calibrated against real releases.</p>{% endif %}
<h2>Coverage {{ badge("measured") }}</h2><table>{{ cov("Features exercised", r.summary.coverage.features) }}
{{ cov("Scenarios evaluated", r.summary.coverage.scenarios) }}{{ cov("Selected scenarios that finished", r.summary.coverage.execution) }}
{{ cov("Backend routes requested", r.summary.coverage.source) }}</table><p class="m">{{ r.limits }}</p>
<h2>Findings</h2>{% for f in r.findings %}<article><h3>{{ f.title }} {{ badge(basis(f)) }}</h3>
<p class="m">{{ f.classification|replace("_", " ") }}. Severity {{ f.severity }}, confidence {{ f.confidence }}.
Reproduced {{ f.reproduced_count }} of {{ f.attempted_count }} times. {{ f.page_url }}</p>
{% if f.verification and f.verification.verdict and f.verification.verdict != "upheld" %}<p>Second look: {{ f.verification.verdict }}. {{ f.verification.reason }}
{% if f.verification.verdict == "rejected" %}It does not count.{% endif %}</p>{% endif %}
{% if f.root_cause.same_cause_as %}<p>It has the same cause as finding {{ f.root_cause.same_cause_as }} and is not counted again.</p>{% endif %}
{% if f.description %}<p>{{ f.description }}</p>{% endif %}{% if f.impact %}<p>Impact: {{ f.impact }}</p>{% endif %}
{% if f.expected %}<p>Expected: {{ f.expected }}</p>{% endif %}{% if f.actual %}<p>Actual: {{ f.actual }}</p>{% endif %}
{% if f.reproduction %}<ol>{% for s in f.reproduction %}<li>{{ s }}</li>{% endfor %}</ol>{% endif %}
{% if f.root_cause.text or f.source_refs|selectattr("path", "defined")|list %}<div class="i"><p>{{ badge("inferred") }} {% if f.root_cause.confirmed_cause %}The error of the application names this place.{% else %}Where to look. This is not confirmed.{% endif %}</p>
{% if f.root_cause.text %}<p>{{ "Cause" if f.root_cause.confirmed_cause else "Likely cause" }} ({{ f.root_cause.confidence }} confidence): {{ f.root_cause.text }}</p>{% endif %}
{% for s in f.source_refs if s.path %}<p><code>{{ s.path }}:{{ s.line_start or 1 }}</code></p>{% endfor %}</div>{% endif %}
</article>{% else %}<p>No findings in this run.</p>{% endfor %}
<h2>Scenarios</h2><table><tr><th>Scenario</th><th>Category</th><th>Result</th><th>Detail</th></tr>
{% for e in r.executions %}<tr><td>{{ e.title }}</td><td>{{ e.category }}</td>
<td>{{ "flaky" if e.flaky else e.status }}{{ " (quarantined)" if e.quarantined }}</td><td>{{ e.summary }}</td></tr>{% endfor %}</table>
<h2>Features not tested in this run</h2>{% if r.untested_features %}<ul>{% for f in r.untested_features %}
<li>{{ f.name }}</li>{% endfor %}</ul>{% else %}<p>None of the discovered features.</p>{% endif %}
</body></html>""")


def to_html(r: dict[str, Any]) -> str:
    return _HTML.render(r=r, basis=_basis)
