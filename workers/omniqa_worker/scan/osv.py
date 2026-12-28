"""Known vulnerabilities from https://osv.dev. Only package names, versions and ecosystems are sent, and only for a
project that allowed it. Traffic goes through the job's proxy like any other."""

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import httpx
from omniqa_contracts.enums import Severity as S

from .lockfiles import Package

URL = "https://api.osv.dev"
BATCH = 500
MAX_PACKAGES = 5000
MAX_DETAILS = 400


class LookupFailed(Exception):
    pass


@dataclass
class Vulnerable:
    package: Package
    ids: list[str]
    severity: S
    summary: str
    fixed: str
    aliases: list[str] = field(default_factory=list)


def lookup(client: httpx.Client, packages: list[Package], check: Callable[[], None]) -> tuple[list[Vulnerable], list[str]]:
    notes = []
    if len(packages) > MAX_PACKAGES:
        notes.append(f"Only the first {MAX_PACKAGES} of {len(packages)} packages were looked up.")
        packages = packages[:MAX_PACKAGES]
    hits: dict[int, list[str]] = {}
    for start in range(0, len(packages), BATCH):
        todo = [(i, None) for i in range(start, min(start + BATCH, len(packages)))]
        while todo:
            check()
            answer = _call(client, "POST", "/v1/querybatch", json={"queries": [
                {"package": {"name": packages[i].name, "ecosystem": packages[i].ecosystem}, "version": packages[i].version}
                | ({"page_token": token} if token else {}) for i, token in todo]}).get("results", [])
            if len(answer) != len(todo):
                raise LookupFailed("api.osv.dev gave an answer that does not fit the question")
            again = []
            for (i, _), result in zip(todo, answer, strict=True):
                hits.setdefault(i, []).extend(str(v["id"]) for v in (result or {}).get("vulns") or [])
                if token := (result or {}).get("next_page_token"):
                    again.append((i, token))
            todo = again
    wanted = list(dict.fromkeys(id_ for ids in hits.values() for id_ in ids))
    if len(wanted) > MAX_DETAILS:
        notes.append(f"Details were loaded for {MAX_DETAILS} of {len(wanted)} known vulnerabilities.")
    details: dict[str, dict[str, Any]] = {}
    for id_ in wanted[:MAX_DETAILS]:
        check()
        if re.fullmatch(r"[\w.:-]{3,80}", id_):
            details[id_] = _call(client, "GET", f"/v1/vulns/{id_}")
    out = [v for i, ids in hits.items() if (v := combine(packages[i], ids, details))]
    return out, notes


def _call(client: httpx.Client, method: str, path: str, **kw) -> dict[str, Any]:
    try:
        r = client.request(method, URL + path, **kw)
        r.raise_for_status()
        body = r.json()
    except httpx.HTTPStatusError as e:
        raise LookupFailed(f"api.osv.dev answered with status {e.response.status_code}") from None
    except (httpx.HTTPError, ValueError):
        raise LookupFailed("api.osv.dev could not be reached") from None
    if not isinstance(body, dict):
        raise LookupFailed("api.osv.dev gave an unexpected answer")
    return body


def combine(package: Package, ids: Iterable[str], details: dict[str, dict[str, Any]]) -> Vulnerable | None:
    """One result per package. Databases describe the same problem under several ids, linked as aliases."""
    kept, seen, aliases, fixed, worst, summary = [], set(), set(), [], S.INFO, ""
    order = [S.INFO, S.LOW, S.MEDIUM, S.HIGH, S.CRITICAL]
    # GitHub's entries carry a severity and a summary, so they come first.
    for id_ in sorted(dict.fromkeys(ids), key=lambda x: (not x.startswith("GHSA-"), x)):
        d = details.get(id_, {})
        if d.get("withdrawn"):
            continue
        names = {id_, *map(str, d.get("aliases") or [])}
        level = severity(d)
        if order.index(level) > order.index(worst):
            worst, summary = level, str(d.get("summary") or summary)
        summary = summary or str(d.get("summary") or "")
        first = [str(e["fixed"]) for a in d.get("affected") or []
                 if (a.get("package") or {}).get("name", "").lower() == package.name.lower()
                 for r in a.get("ranges") or [] if r.get("type") != "GIT"
                 for e in r.get("events") or [] if e.get("fixed") and _key(str(e["fixed"])) > _key(package.version)]
        if first:
            fixed.append(min(first, key=_key))
        if not names & seen:
            kept.append(id_)
        seen |= names
        aliases |= names
    if not kept:
        return None
    if package.dev and order.index(worst) > order.index(S.MEDIUM):
        worst = S.MEDIUM  # not part of what visitors can reach
    # The version that fixes every one of them, as far as the entries say.
    return Vulnerable(package, kept, worst, summary[:300], max(fixed, key=_key) if fixed else "", sorted(x for x in aliases if x.startswith("CVE-"))[:20])


def _key(version: str) -> list[tuple[int, int | str]]:
    """Good enough to order fixed versions for display. OSV itself decided what is affected."""
    return [(1, int(p)) if p.isdigit() else (0, p) for p in re.split(r"[.+-]", version.lstrip("v"))]


def severity(d: dict[str, Any]) -> S:
    named = str((d.get("database_specific") or {}).get("severity") or "").upper()
    if named in ("LOW", "MODERATE", "MEDIUM", "HIGH", "CRITICAL"):
        return S.MEDIUM if named == "MODERATE" else S(named.lower())
    scores = [x for s in d.get("severity") or [] if (x := cvss3(str(s.get("score") or ""))) is not None]
    if not scores:
        return S.MEDIUM  # unknown
    top = max(scores)
    return S.CRITICAL if top >= 9 else S.HIGH if top >= 7 else S.MEDIUM if top >= 4 else S.LOW


def cvss3(vector: str) -> float | None:
    """Base score of a CVSS 3.x vector, by the formula of the public specification."""
    if not vector.startswith("CVSS:3"):
        return None
    m = dict(p.split(":", 1) for p in vector.split("/")[1:] if ":" in p)
    changed = m.get("S") == "C"
    try:
        impact = {"H": 0.56, "L": 0.22, "N": 0.0}
        iss = 1 - math.prod(1 - impact[m[k]] for k in ("C", "I", "A"))
        exploit = (8.22 * {"N": 0.85, "A": 0.62, "L": 0.55, "P": 0.2}[m["AV"]] * {"L": 0.77, "H": 0.44}[m["AC"]]
                   * {"N": 0.85, "L": 0.68 if changed else 0.62, "H": 0.5 if changed else 0.27}[m["PR"]]
                   * {"N": 0.85, "R": 0.62}[m["UI"]])
    except KeyError:
        return None
    score = 7.52 * (iss - 0.029) - 3.25 * (iss - 0.02) ** 15 if changed else 6.42 * iss
    if score <= 0:
        return 0.0
    total = min(10, (1.08 if changed else 1) * (score + exploit))
    return math.ceil(round(total * 10, 5)) / 10
