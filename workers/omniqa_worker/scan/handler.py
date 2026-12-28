"""security.scan: static rules and vulnerable packages. Nothing in the repository is executed, built or installed."""

import hashlib
import re
import time
from collections import Counter

import httpx
from omniqa_contracts.discovery import Observation, StaticIssue
from omniqa_contracts.enums import EvidenceLevel, EvidenceType, Severity

from ..repo.analyze import analyze_tree
from ..repo.index import load
from ..repo.source import open_source
from . import lockfiles, osv, rules

MAX_RESULTS = 200
_ORDER = [Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW, Severity.INFO]


def scan(ctx) -> dict:
    started = time.monotonic()
    found: list[Observation] = []
    metrics: dict[str, dict] = {}
    problems: dict[str, str] = {}
    try:
        ctx.event("scan.fetching", "Reading the repository")
        root, commit = open_source(ctx, ctx.input.source)
        if "rules" in ctx.input.checks:
            ctx.event("scan.rules", "Checking the code with static rules")
            results, metrics["rules"] = _rules(ctx, root)
            found += results
        if "dependencies" in ctx.input.checks:
            packages, notes = lockfiles.read(root, ctx.check_cancelled)
            ctx.event("scan.dependencies", f"Looking up {len(packages)} public packages at api.osv.dev")
            try:
                results, more = _dependencies(ctx, packages)
                found += results
            except osv.LookupFailed as e:
                results, more, problems["dependencies"] = [], [], f"{e}. The packages were not checked."
            if not packages:
                problems["dependencies"] = "No file with exact package versions was found, so nothing was checked."
            metrics["dependencies"] = {"packages": len(packages), "vulnerable": len(results), "source": "https://osv.dev",
                                       "notes": (notes + more)[:50]}
    finally:
        ctx.meter("analysis_seconds", time.monotonic() - started)
    found.sort(key=lambda o: _ORDER.index(o.severity))
    report = ctx.upload_json(EvidenceType.SCAN_REPORT, {
        "commit_sha": commit, "metrics": metrics, "results": [o.model_dump(mode="json") for o in found[:2000]]}, "Repository scan")
    for o in found:
        o.evidence_ids = [report]
    if len(found) > MAX_RESULTS:
        for m in metrics.values():
            m.setdefault("notes", []).append(
                f"The {MAX_RESULTS} most severe of {len(found)} results became findings. The report lists more.")
    ctx.event("scan.finished", f"Found {len(found)} possible problems", commit_sha=commit)
    return {"observations": [o.model_dump(mode="json") for o in found[:MAX_RESULTS]], "metrics": metrics,
            "problems": problems, "commit_sha": commit}


# ---------------------------------------------------------------- rules
def _rules(ctx, root) -> tuple[list[Observation], dict]:
    bundle = analyze_tree(root, check=ctx.check_cancelled)
    repo = load(root, ctx.check_cancelled)
    issues = bundle.static_issues + rules.run(repo, ctx.check_cancelled)
    results = observations(issues)
    return results, {"files": len(repo.files), "results": len(results), "by_rule": dict(Counter(i.rule for i in issues)),
                     "notes": repo.notes()[:50]}


def observations(issues: list[StaticIssue]) -> list[Observation]:
    """The key uses the code instead of the line number, so an edit elsewhere in the file does not make a new finding."""
    out, seen = [], Counter()
    for i in issues:
        code = re.sub(r"\s+", " ", i.ref.excerpt or "").strip()
        base = hashlib.sha256(f"{i.rule}|{i.ref.path}|{code}".encode()).hexdigest()[:16]
        seen[base] += 1
        rule = rules.RULES.get(i.rule)
        where = f"{i.ref.path}:{i.ref.line_start}"
        out.append(Observation(
            key=f"rule:{i.rule}:{base}" + (f":{seen[base]}" if seen[base] > 1 else ""), kind="static_rule",
            title=f"{i.title} ({i.ref.path.rsplit('/', 1)[-1]})"[:300],
            detail=f"{i.detail} Found at {where} by reading the code. It has not been tested on a running application.".strip(),
            severity=i.severity, evidence_level=EvidenceLevel.CORRELATED, reproduction=[f"Open {where}"],
            data={"check": "rules", "rule": i.rule, "confidence": i.confidence, "category": i.category,
                  "source": [r.model_dump() for r in (i.ref, i.source) if r], **({"fix": rule.fix, "cwe": rule.cwe} if rule else {})}))
    return out


# ---------------------------------------------------------------- packages
def _dependencies(ctx, packages: list[lockfiles.Package]) -> tuple[list[Observation], list[str]]:
    if not packages:
        return [], []
    # Certificates are always checked here, also on a local agent.
    with httpx.Client(proxy=ctx.proxy_url, trust_env=False, timeout=30, headers={"User-Agent": "OmniQA"}) as client:
        vulnerable, notes = osv.lookup(client, packages, ctx.check_cancelled)
    return [_package(v) for v in vulnerable], notes


def _package(v: osv.Vulnerable) -> Observation:
    p = v.package
    fix = f"Update {p.name} to {v.fixed} or later." if v.fixed else "No fixed version is listed. Look for a replacement."
    count = f"{len(v.ids)} known vulnerabilities" if len(v.ids) > 1 else "a known vulnerability"
    dev = " It is only used for development." if p.dev else ""
    return Observation(
        key=f"package:{p.ecosystem}:{p.name}:{p.version}", kind="vulnerable_dependency",
        title=f"{p.name} {p.version} has {count}",
        detail=f"{v.summary}{'.' if v.summary and not v.summary.endswith('.') else ''} Listed as {', '.join(v.ids[:10])}."
        f"{dev} OmniQA did not check whether your code uses the vulnerable part.".strip(),
        severity=v.severity, evidence_level=EvidenceLevel.CORRELATED,
        reproduction=[f"Find {p.name} in {p.path}", f"Look up https://osv.dev/vulnerability/{v.ids[0]}"],
        data={"check": "dependencies", "rule": "vulnerable-dependency", "ids": v.ids[:50], "aliases": v.aliases,
              "fixed_version": v.fixed, "ecosystem": p.ecosystem, "fix": fix, "expected": "No known vulnerabilities",
              "actual": f"{p.name} {p.version}: {', '.join(v.ids[:5])}", "source": [{"path": p.path, "line_start": p.line}]})
