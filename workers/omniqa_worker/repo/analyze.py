"""Builds the AnalysisBundle. Reads files only: nothing from the repository is imported, built or executed."""

import re
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from omniqa_contracts.discovery import AnalysisBundle, RouteInfo, SourceRef, StaticIssue
from omniqa_contracts.enums import Confidence, Severity

from . import flow, flow_js, flow_python, manifests, rules, schemas_code, secrets
from .csharp_code import CSharpCode
from .go_code import GoCode
from .index import Repo, Resolver, index, load, resolve
from .java_code import JavaCode
from .js_code import JsCode
from .languages import UNPARSED_CODE
from .php_code import PhpCode
from .python_code import AUTH_PATH, PythonCode
from .rust_code import RustCode

MAX_SYMBOLS = 50_000


def _secret_issues(repo: Repo) -> list[StaticIssue]:
    out = []
    for f in repo.files.values():
        name = f.path.rsplit("/", 1)[-1]
        if name.endswith((".example", ".sample", ".template")) or f.language == "markdown":
            continue
        test = bool(re.search(r"(^|/)(tests?|__tests__|fixtures?|spec)/|(^|/)test_|\.(test|spec)\.", f.path))
        for rule, offset, confidence in secrets.find(f.text)[:50]:
            line = f.text.count("\n", 0, offset) + 1
            out.append(StaticIssue(
                rule=f"secret-{rule}", title="Credential committed to the repository", category="secrets",
                severity=Severity.LOW if test else Severity.HIGH if confidence == "high" else Severity.MEDIUM,
                confidence=Confidence.LOW if test else Confidence(confidence),
                detail="The value was removed from this report. Rotate it if it is real.",
                ref=SourceRef(path=f.path, line_start=line, excerpt=f.lines(line))))
    return out


def _guard_issues(routes: list[RouteInfo]) -> list[StaticIssue]:
    """A route without the guard its neighbours have. Convention-based, so confidence stays low or medium."""
    out = []
    by_file: dict[str, list[RouteInfo]] = {}
    for r in routes:
        if r.kind == "backend":
            by_file.setdefault(r.ref.path, []).append(r)
    for r in (r for group in by_file.values() for r in group):
        if r.auth or AUTH_PATH.search(r.path) or r.method in ("OPTIONS", "HEAD"):
            continue
        group = by_file[r.ref.path]
        writes = r.method in ("POST", "PUT", "PATCH", "DELETE")
        admin = re.search(r"(?i)(^|/)(admin|internal|manage)(/|$)", r.path)
        guarded = [x for x in group if x.auth]
        similar = [x for x in guarded if (x.method in ("POST", "PUT", "PATCH", "DELETE")) == writes]
        if not (admin or (writes and len(similar) * 2 >= len(group) / 2 and similar)):
            continue
        neighbours = ", ".join(sorted({g for x in guarded for g in x.auth})[:4])
        out.append(StaticIssue(
            rule="missing-auth-guard", title=f"No visible access check on {r.method or 'ANY'} {r.path}",
            category="authorization", severity=Severity.HIGH, ref=r.ref,
            confidence=Confidence.MEDIUM if admin and guarded else Confidence.LOW,
            detail=(f"Other routes in this file use: {neighbours}. " if neighbours else "") +
            "The check may exist in middleware or in a function this analysis does not follow. Confirm it at run time."))
    return out


def analyze_tree(root: Path, *, commit_sha: str | None = None, branch: str | None = None,
                 check: Callable[[], None] = lambda: None) -> AnalysisBundle:
    repo = load(root, check)
    index(repo, check)
    resolver = Resolver(repo)
    imports = resolve(repo, resolver)
    check()
    py, js = PythonCode(repo, resolver), JsCode(repo, resolver)
    py.run()
    check()
    js.run()
    others = [cls(repo, resolver) for cls in (JavaCode, GoCode, RustCode, PhpCode, CSharpCode) if repo.of(*cls.languages)]
    for x in others:
        check()
        try:
            x.run()
        except RecursionError:
            repo.note(f"{x.languages[0]}: some code is nested too deeply, so routes, models or tests may be missing.")
    check()
    report = flow.Report(repo)
    flow_python.analyze(py, report)
    flow_js.analyze(js, report, check)
    deps = manifests.dependencies(repo)
    routes = sorted([r for x in (py, js, *others) for r in x.routes], key=lambda r: (r.path, r.method or "", r.ref.path, r.ref.line_start))
    unique = {(r.kind, r.method, r.path, r.ref.path, r.ref.line_start): r for r in routes}
    routes = list(unique.values())

    models = [*py.models, *(m for x in others for m in x.models), *schemas_code.models(repo)]
    check()
    business = rules.extract(repo, py, js, resolver, routes, models)

    languages = Counter("typescript" if i["language"] == "tsx" else i["language"] for i in repo.inventory)
    for lang in sorted(set(languages) & UNPARSED_CODE):
        repo.note(f"{lang} files were counted but not parsed.")
    symbols = [s for f in repo.files.values() for s in f.symbols]
    if len(symbols) > MAX_SYMBOLS:
        repo.note(f"Only the first {MAX_SYMBOLS} of {len(symbols)} symbols are included.")

    return AnalysisBundle(
        commit_sha=commit_sha, branch=branch, languages=dict(languages.most_common()),
        frameworks=manifests.frameworks(repo, deps), dependencies=deps, files=repo.inventory,
        symbols=symbols[:MAX_SYMBOLS], imports=imports, routes=routes,
        api_calls=[*js.api_calls, *(c for x in others for c in getattr(x, "api_calls", ())), *schemas_code.form_targets(repo)],
        models=models, rules=[r.model_dump(mode="json") for r in business],
        components=js.components, elements=schemas_code.elements(repo), tests=[t for x in (py, js, *others) for t in x.tests],
        static_issues=flow.combine(py.issues + js.issues, list(report.found.values())) + _secret_issues(repo) + _guard_issues(routes),
        config_keys=manifests.config_keys(repo), unresolved=repo.notes())
