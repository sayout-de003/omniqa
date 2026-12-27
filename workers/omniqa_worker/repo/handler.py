"""repository.analyze"""

import time

from omniqa_contracts.enums import EvidenceType

from .analyze import analyze_tree
from .source import open_source


def analyze(ctx) -> dict:
    started = time.monotonic()
    source = ctx.input.source
    try:
        ctx.event("repository.fetching", "Reading the repository")
        root, commit = open_source(ctx, source)
        ctx.event("repository.analyzing", "Analyzing source code", commit_sha=commit)
        bundle = analyze_tree(root, commit_sha=commit, branch=source.branch, check=ctx.check_cancelled)
    finally:
        ctx.meter("analysis_seconds", time.monotonic() - started)
    counts = {"files": len(bundle.files), "symbols": len(bundle.symbols), "routes": len(bundle.routes),
              "models": len(bundle.models), "tests": len(bundle.tests), "static_issues": len(bundle.static_issues)}
    evidence_id = ctx.upload_json(EvidenceType.ANALYSIS_BUNDLE, bundle, "Repository analysis")
    ctx.event("repository.analyzed", f"Found {counts['routes']} routes and {counts['tests']} tests", **counts)
    return {"bundle_evidence_id": evidence_id, "commit_sha": commit, "branch": source.branch, "counts": counts}
