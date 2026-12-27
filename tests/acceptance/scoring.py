"""Scores a finished run against the hidden manifest. Pure functions: no database, no network."""

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# These say "we are not claiming an application defect", so they are neither hits nor false positives.
NOT_CLAIMS = {"unverified", "flaky_test", "infrastructure_failure", "environment_failure", "configuration_issue"}
_ORIGIN = re.compile(r"https?://[^/\s\"']+")
_PATH = re.compile(r"/[^\s\"'<>|,;)]*")


@dataclass
class Claim:
    """The parts of a finding that scoring looks at."""

    id: str
    title: str
    classification: str
    severity: str = "medium"
    key: str = ""
    description: str = ""
    expected: str = ""
    actual: str = ""
    page_url: str = ""
    reproduction: list[Any] = field(default_factory=list)
    source_refs: list[dict[str, Any]] = field(default_factory=list)
    reproduced_count: int = 0
    attempted_count: int = 0


def _steps(claim: Claim) -> str:
    return "\n".join(s if isinstance(s, str) else json.dumps(s, default=str) for s in claim.reproduction)


def paths_in(claim: Claim) -> set[str]:
    text = "\n".join([claim.page_url, claim.title, claim.key, claim.description, claim.actual, _steps(claim)])
    return {p.rstrip(".:") for p in _PATH.findall(_ORIGIN.sub(" ", text).replace("|", " "))} | {
        p for p in _PATH.findall(_ORIGIN.sub("", claim.page_url))}


def matches(claim: Claim, rule: dict[str, str]) -> bool:
    def found(pattern: str, text: str) -> bool:
        return re.search(pattern, text, re.IGNORECASE) is not None

    text = "\n".join([claim.title, claim.description, claim.expected, claim.actual, claim.key])
    if not any(found(rule["route"], p) for p in paths_in(claim)):
        return False
    if not found(rule["text"], text) or ("not_text" in rule and found(rule["not_text"], text)):
        return False
    return "method" not in rule or found(rf"\b{rule['method']}\b", f"{text}\n{_steps(claim)}")


def accepted_lines(root: Path, path: str, anchor: str) -> tuple[int, int]:
    """The function that contains the anchor in Python files, else the anchor's line with two lines around it."""
    source = (root / path).read_text()
    line = source[: source.index(anchor)].count("\n") + 1
    if path.endswith(".py"):
        spans = [(n.lineno, n.end_lineno or n.lineno) for n in ast.walk(ast.parse(source))
                 if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.lineno <= line <= (n.end_lineno or 0)]
        if spans:
            return max(spans)
    return max(1, line - 2), line + 2


def reference_is_correct(ref: dict[str, Any], accepted: list[dict[str, str]], root: Path) -> bool:
    start = ref.get("line_start") or 1
    end = ref.get("line_end") or start
    for a in accepted:
        if str(ref.get("path", "")).removeprefix("./") != a["path"]:
            continue
        low, high = accepted_lines(root, a["path"], a["anchor"])
        # A reference to a whole large file is not a location.
        if start <= high and end >= low and end - start <= max(80, 2 * (high - low)):
            return True
    return False


def _ratio(n: int, total: int) -> float | None:
    return round(n / total, 3) if total else None


def score(manifest: dict[str, Any], *, app_root: Path, claims: list[Claim], features: list[dict[str, str]],
          exercised_feature_ids: set[str], first: dict[str, str], repeat: dict[str, str],
          usage: dict[str, float]) -> dict[str, Any]:
    """`first` and `repeat` map a scenario version id to its status in the original and the repeated run."""
    # 1 and 2: features
    discovered, exercised = {}, []
    for f in manifest["features"]:
        pattern = re.compile(f["pattern"], re.IGNORECASE)
        hits = [x["id"] for x in features if any(pattern.search(x.get(k) or "") for k in ("name", "key", "description"))]
        if hits:
            discovered[f["id"]] = hits
            if exercised_feature_ids & set(hits):
                exercised.append(f["id"])

    # 3, 4 and 5: findings
    detected: dict[str, list[str]] = {}
    reproduced, false_positives = set(), []
    refs_total = refs_correct = 0
    asserted = [c for c in claims if c.classification not in NOT_CLAIMS]
    for c in asserted:
        hit = [d for d in manifest["defects"] if matches(c, d["match"])]
        if not hit:
            decoy = next((d["id"] for d in manifest["decoys"] if matches(c, d["match"])), None)
            false_positives.append({"id": c.id, "title": c.title, "classification": c.classification, "decoy": decoy})
            continue
        for d in hit:
            detected.setdefault(d["id"], []).append(c.id)
            if c.reproduced_count > 0:
                reproduced.add(d["id"])
        accepted = [s for d in hit for s in d["source"]]
        refs_total += len(c.source_refs)
        refs_correct += sum(reference_is_correct(r, accepted, app_root) for r in c.source_refs)

    # 6: scenarios evaluated in both runs
    both = [v for v in first if first[v] in ("passed", "failed") and repeat.get(v) in ("passed", "failed")]
    stable = sum(first[v] == repeat[v] for v in both)
    total = len(manifest["defects"])
    firm = [x for x in false_positives if x["classification"] != "potential_bug"]
    return {
        "features": {"known": len(manifest["features"]), "discovered": len(discovered),
                     "ratio": _ratio(len(discovered), len(manifest["features"])),
                     "missed": [f["name"] for f in manifest["features"] if f["id"] not in discovered]},
        "features_exercised": {"count": len(exercised), "ratio": _ratio(len(exercised), len(discovered))},
        "defects": {"seeded": total, "detected": len(detected), "reproduced": len(reproduced),
                    "detected_ratio": _ratio(len(detected), total), "reproduced_ratio": _ratio(len(reproduced), total),
                    "matches": detected, "missed": [d["id"] for d in manifest["defects"] if d["id"] not in detected]},
        "false_positives": {"count": len(false_positives), "firm": len(firm),
                            "potential": len(false_positives) - len(firm),
                            "decoys_hit": sorted({x["decoy"] for x in false_positives if x["decoy"]}),
                            "precision": _ratio(len(asserted) - len(false_positives), len(asserted)),
                            "items": false_positives},
        "source_references": {"checked": refs_total, "correct": refs_correct, "ratio": _ratio(refs_correct, refs_total)},
        "scenarios": {"executed": len(first), "compared": len(both), "same_result": stable,
                      "blocked": sum(s == "blocked" for s in first.values()), "ratio": _ratio(stable, len(both))},
        "cost": usage,
        "self_reproduction": {
            "claims": len(asserted), "attempted": sum(c.attempted_count > 0 for c in asserted),
            "reproduced": sum(c.reproduced_count > 0 for c in asserted),
            "ratio": _ratio(sum(c.reproduced_count > 0 for c in asserted), len(asserted))},
    }


def check_gate(result: dict[str, Any], gate: dict[str, dict[str, float]]) -> list[str]:
    """Rules are {"defects.detected_ratio": {"min": 0.3}}. A value that could not be measured fails its rule."""
    failures = []
    for path, limit in gate.items():
        value: Any = result
        for part in path.split("."):
            value = value[part]
        if value is None:
            failures.append(f"{path} could not be measured")
        elif "min" in limit and value < limit["min"]:
            failures.append(f"{path} is {value}, below {limit['min']}")
        elif "max" in limit and value > limit["max"]:
            failures.append(f"{path} is {value}, above {limit['max']}")
    return failures


def to_markdown(mode: str, r: dict[str, Any], failures: list[str]) -> str:
    def pct(x: float | None) -> str:
        return "not measured" if x is None else f"{x:.0%}"

    f, d, fp, s, sc, sr = (r["features"], r["defects"], r["false_positives"], r["source_references"], r["scenarios"],
                           r["self_reproduction"])
    cost = ", ".join(f"{k} {v:,.0f}" for k, v in sorted(r["cost"].items())) or "none recorded"
    lines = [
        f"# OmniQA benchmark: {mode}", "",
        f"**Gate: {'failed' if failures else 'passed'}**", *[f"- {x}" for x in failures], "",
        "| Question | Result |", "| --- | --- |",
        f"| 1. Features discovered | {f['discovered']} of {f['known']} ({pct(f['ratio'])}) |",
        f"| 2. Discovered features exercised | {r['features_exercised']['count']} of {f['discovered']} |",
        f"| 3. Seeded defects reproduced | {d['reproduced']} of {d['seeded']} (detected: {d['detected']}) |",
        f"| 4. False positives | {fp['firm']} firm, {fp['potential']} potential; precision {pct(fp['precision'])} |",
        f"| 5. Correct source references | {s['correct']} of {s['checked']} |",
        f"| 6. Scenarios with the same result twice | {sc['same_result']} of {sc['compared']} ({sc['blocked']} blocked) |",
        f"| 7. Cost | {cost} |",
        f"| 8. Own findings reproduced | {sr['reproduced']} of {sr['claims']} |", "",
        f"Missed features: {', '.join(f['missed']) or 'none'}", "",
        f"Missed defects: {', '.join(d['missed']) or 'none'}", "",
        "## Findings that match no seeded defect", "",
        "Counted as false positives. Check them by hand: one may be a real defect that nobody seeded.", "",
        *([f"- {x['title']} ({x['classification']}{', decoy ' + x['decoy'] if x['decoy'] else ''})" for x in fp["items"]]
          or ["None"]), "",
    ]
    return "\n".join(lines)
