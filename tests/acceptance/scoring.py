"""Scores a finished run against the hidden manifest. Pure functions: no database, no network."""

import ast
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# These say "we are not claiming an application defect", so they are neither hits nor false positives.
NOT_CLAIMS = {"unverified", "flaky_test", "infrastructure_failure", "environment_failure", "configuration_issue"}
# Not a claim that something is wrong. They still count as wrong when they are used for one, see `score_claims`.
ADVICE = {"improvement", "expected_behavior"}
# Words that say "this does not work". Advice that uses them is a claim under a softer name.
_FAILURE = re.compile(r"\b(bugs?|defects?|broken|fails?|failed|failure|crash\w*|5\d\d|server error|incorrect|wrong|violat\w*|"
                      r"data loss|leaks?|unauthori[sz]ed|vulnerab\w*)\b", re.IGNORECASE)
_SEVERITIES = ["info", "low", "medium", "high", "critical"]
MODES = ("black_box", "white_box", "twin")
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
    dimension: str = ""


def _steps(claim: Claim) -> str:
    return "\n".join(s if isinstance(s, str) else json.dumps(s, default=str) for s in claim.reproduction)


def paths_in(claim: Claim) -> set[str]:
    text = "\n".join([claim.page_url, claim.title, claim.key, claim.description, claim.actual, _steps(claim)])
    return {p.rstrip(".:") for p in _PATH.findall(_ORIGIN.sub(" ", text).replace("|", " "))} | {
        p for p in _PATH.findall(_ORIGIN.sub("", claim.page_url))}


def matches(claim: Claim, rule: dict[str, Any]) -> bool:
    def found(pattern: str, text: str) -> bool:
        return re.search(pattern, text, re.IGNORECASE) is not None

    text = "\n".join([claim.title, claim.description, claim.expected, claim.actual, claim.key])
    if not any(found(rule["route"], p) for p in paths_in(claim)):
        return False
    if not found(rule["text"], text) or ("not_text" in rule and found(rule["not_text"], text)):
        return False
    if not all(found(pattern, text) for pattern in rule.get("all", [])):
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


def _excused(claim: Claim, hit: list[dict[str, Any]], decoy: str | None) -> bool:
    """Whether advice may stay out of the precision. Only when it does not claim that something is wrong."""
    if claim.classification == "expected_behavior":
        return not hit  # it names a seeded defect as intended: wrong
    text = "\n".join([claim.title, claim.description, claim.expected, claim.actual])
    return bool(hit) or (decoy is None and claim.severity in ("info", "low") and not _FAILURE.search(text))


def score_claims(manifest: dict[str, Any], claims: list[Claim]) -> dict[str, Any]:
    """Precision over real claims. Advice is counted on its own, unless it hides a claim."""
    count, wrong, advice, understated, hidden = 0, 0, 0, [], []
    ux_total, ux_valid, close, compared = 0, 0, 0, 0
    for c in claims:
        if c.classification in NOT_CLAIMS:
            continue
        hit = [d for d in manifest["defects"] if matches(c, d["match"])]
        decoy = next((d["id"] for d in manifest["decoys"] if matches(c, d["match"])), None)
        if c.classification in ADVICE:
            if _excused(c, hit, decoy):
                advice += 1
                if hit:
                    understated.append({"id": c.id, "title": c.title, "defects": [d["id"] for d in hit]})
                continue
            hidden.append({"id": c.id, "title": c.title, "classification": c.classification})
            count, wrong = count + 1, wrong + 1
            continue
        right = _specific(manifest, hit)
        count, wrong = count + 1, wrong + (not right)
        if c.classification == "ux_concern" or c.dimension == "ux":
            ux_total, ux_valid = ux_total + 1, ux_valid + right
        for d in hit if right else []:
            if "severity" in d and c.severity in _SEVERITIES:
                compared += 1
                close += abs(_SEVERITIES.index(d["severity"]) - _SEVERITIES.index(c.severity)) <= 1
    return {
        "claims": {"count": count, "wrong": wrong, "precision": _ratio(count - wrong, count)},
        "improvements": {"count": advice, "understated": understated, "hidden": len(hidden), "hidden_claims": hidden},
        "ux": {"claims": ux_total, "valid": ux_valid, "ratio": _ratio(ux_valid, ux_total)},
        "severity": {"compared": compared, "within_one_level": close, "ratio": _ratio(close, compared)},
    }


def stage(manifest: dict[str, Any], claims: list[Claim]) -> dict[str, Any]:
    """The same few numbers at each step of one run, so that the steps can be compared."""
    real = [c for c in claims if c.classification not in NOT_CLAIMS and c.classification not in ADVICE]
    hits = [[d for d in manifest["defects"] if matches(c, d["match"])] for c in real]
    return {"detected": len({d["id"] for hit in hits if _specific(manifest, hit) for d in hit}), "seeded": len(manifest["defects"]),
            **score_claims(manifest, claims)["claims"]}


def stages_to_markdown(stages: dict[str, dict[str, Any]], twin: bool) -> str:
    """On the twin every claim is wrong, so only their number says something."""
    lines = ["", "## With Claude Code as the brain", "", "| Step | Defects detected | Claims | Precision |", "| --- | --- | --- | --- |"]
    for name, x in stages.items():
        lines.append(f"| {name} | {'–' if twin else str(x['detected']) + ' of ' + str(x['seeded'])} | {x['count']} | {'–' if twin else pct(x['precision'])} |")
    return "\n".join([*lines, ""])


def _specific(manifest: dict[str, Any], hit: list[dict[str, Any]]) -> bool:
    """In the manifests that name their application, a finding that fits more than two defects is too vague to count."""
    return bool(hit) and ("application" not in manifest or len(hit) <= 2)


def execution_lines(result: dict[str, Any] | None) -> list[str]:
    """What an execution really sent, in order, as "METHOD path status"."""
    return [f"{x.get('method', '')} {_ORIGIN.sub('', str(x.get('route', '')))} {x.get('status', '')}"
            for x in (result or {}).get("requests", [])]


def _in_order(lines: list[str], steps: list[str]) -> bool:
    position = 0
    for step in steps:
        while position < len(lines) and not re.search(step, lines[position], re.IGNORECASE):
            position += 1
        if position == len(lines):
            return False
        position += 1
    return True


def score_coverage(manifest: dict[str, Any], *, rules: list[dict[str, Any]], executions: list[list[str]],
                   transitions_seen: list[list[str]], detected: set[str]) -> dict[str, Any]:
    """Which documented rules, state changes and workflows were known and tested. A found defect proves its rule tested."""
    known, tested, moved, walked = set(), set(), set(), set()
    for r in manifest.get("rules", []):
        hits = [x for x in rules if all(re.search(p, f"{x['key']}\n{x['statement']}\n{json.dumps(x['definition'], default=str)}",
                                                  re.IGNORECASE) for p in r["patterns"])]
        if hits:
            known.add(r["id"])
        if any(x["last_result"] in ("held", "violated") for x in hits) or detected & set(r.get("defects", [])):
            tested.add(r["id"])
    seen = {(str(e).lower().rstrip("s"), str(a).lower(), str(b).lower()) for e, a, b in transitions_seen}
    for t in manifest.get("transitions", []):
        if (any(_in_order(x, t["steps"]) for x in executions) or detected & set(t.get("defects", []))
                or (t["entity"], t["from"], t["to"]) in seen):
            moved.add(t["id"])
    for w in manifest.get("workflows", []):
        if any(_in_order(x, w["steps"]) for x in executions):
            walked.add(w["id"])

    def part(name: str, done: set[str]) -> dict[str, Any]:
        everything = [x["id"] for x in manifest.get(name, [])]
        return {"total": len(everything), "tested": len(done), "ratio": _ratio(len(done), len(everything)),
                "missed": [x for x in everything if x not in done]}

    return {"rules": part("rules", tested) | {"known": len(known)}, "transitions": part("transitions", moved),
            "workflows": part("workflows", walked)}


def score_twin(manifest: dict[str, Any], claims: list[Claim], usage: dict[str, float]) -> dict[str, Any]:
    """Every seeded defect is fixed in the twin, so whatever is claimed there is a false alarm."""
    alarms, advice = [], 0
    for c in claims:
        if c.classification in NOT_CLAIMS or c.classification == "expected_behavior":
            continue
        shape = [d["id"] for d in manifest["defects"] if matches(c, d["match"])]
        decoy = next((d["id"] for d in manifest["decoys"] if matches(c, d["match"])), None)
        if c.classification == "improvement" and _excused(c, [], decoy):
            advice += 1
            continue
        alarms.append({"id": c.id, "title": c.title, "classification": c.classification, "decoy": decoy, "shape": shape})
    firm = sum(x["classification"] != "potential_bug" for x in alarms)
    return {"false_alarms": {"count": len(alarms), "firm": firm, "potential": len(alarms) - firm,
                             "of_fixed_defects": len([x for x in alarms if x["shape"]]),
                             "shapes": sorted({s for x in alarms for s in x["shape"]}),
                             "decoys_hit": sorted({x["decoy"] for x in alarms if x["decoy"]}), "items": alarms},
            "improvements": {"count": advice}, "cost": usage}


def _by_category(manifest: dict[str, Any], detected: dict[str, list[str]], reproduced: set[str]) -> dict[str, Any]:
    out = {}
    for category in sorted({d["category"] for d in manifest["defects"] if "category" in d}):
        ids = {d["id"] for d in manifest["defects"] if d.get("category") == category}
        out[category] = {"seeded": len(ids), "detected": len(ids & set(detected)), "reproduced": len(ids & reproduced),
                         "ratio": _ratio(len(ids & set(detected)), len(ids))}
    return out


def total(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Adds up applications of one mode. Ratios come from the sums, so a small application weighs less than a large one."""
    out: dict[str, Any] = {}
    for mode in MODES:
        runs = [r for r in results if r["mode"] == mode]
        if not runs:
            continue
        if mode == "twin":
            out[mode] = {"applications": len(runs), **{k: sum(r["false_alarms"][k] for r in runs)
                                                       for k in ("count", "firm", "of_fixed_defects")}}
            continue
        seeded, detected, reproduced = (sum(r["defects"][k] for r in runs) for k in ("seeded", "detected", "reproduced"))
        count, wrong = (sum(r["claims"][k] for r in runs) for k in ("count", "wrong"))
        categories: dict[str, dict[str, Any]] = {}
        for r in runs:
            for name, c in r["by_category"].items():
                sums = categories.setdefault(name, {"seeded": 0, "detected": 0})
                sums["seeded"] += c["seeded"]
                sums["detected"] += c["detected"]
        # A detection only shows insight when the same thing is not also claimed where it is fixed.
        fixed = {r["application"]: set(r["false_alarms"]["shapes"]) for r in results if r["mode"] == "twin"}
        paired = [r for r in runs if r["application"] in fixed]
        told_apart = sum(len(set(r["defects"]["matches"]) - fixed[r["application"]]) for r in paired)
        meters = sorted({k for r in runs for k in r["cost"]})
        out[mode] = {
            "applications": len(runs), "seeded": seeded, "detected": detected, "recall": _ratio(detected, seeded),
            "reproduced": reproduced, "reproduced_ratio": _ratio(reproduced, seeded),
            "precision": _ratio(count - wrong, count), "claims": count,
            "improvements": sum(r["improvements"]["count"] for r in runs),
            "by_category": {k: v | {"ratio": _ratio(v["detected"], v["seeded"])} for k, v in sorted(categories.items())},
            "told_apart": {"detected": sum(r["defects"]["detected"] for r in paired), "not_claimed_on_twin": told_apart},
            "usage_per_confirmed_defect": {m: round(sum(r["cost"].get(m, 0) for r in runs) / reproduced, 1)
                                           for m in meters} if reproduced else None,
        }
    return out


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
        if hit and c.classification == "improvement":
            continue  # calling a defect an improvement earns nothing; `improvements.understated` shows it
        if not _specific(manifest, hit) or c.classification == "expected_behavior":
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
    return score_claims(manifest, claims) | {
        "by_category": _by_category(manifest, detected, reproduced),
        "usage_per_confirmed_defect": {k: round(v / len(reproduced), 1) for k, v in usage.items()} if reproduced else None,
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


def pct(x: float | None) -> str:
    return "not measured" if x is None else f"{x:.0%}"


def twin_to_markdown(application: str, r: dict[str, Any], failures: list[str]) -> str:
    a = r["false_alarms"]
    return "\n".join([
        f"# OmniQA benchmark: {application}, corrected twin", "",
        f"**Gate: {'failed' if failures else 'passed'}**", *[f"- {x}" for x in failures], "",
        "Every seeded defect is fixed here. Each claim is a false alarm until a person shows otherwise.", "",
        "| Question | Result |", "| --- | --- |",
        f"| False alarms | {a['count']} ({a['firm']} firm, {a['potential']} potential) |",
        f"| Claims of a defect that is fixed | {a['of_fixed_defects']} |",
        f"| Improvements, counted apart | {r['improvements']['count']} |", "",
        *([f"- {x['title']} ({x['classification']})" for x in a["items"]] or ["None"]), ""])


def _more(r: dict[str, Any]) -> list[str]:
    """The questions that only the newer manifests can answer in full."""
    c, i, u, s = r["claims"], r["improvements"], r["ux"], r["severity"]
    lines = ["## Claims and advice", "", "| Question | Result |", "| --- | --- |",
             f"| Precision without honest advice | {pct(c['precision'])} of {c['count']} claims |",
             f"| Improvements, counted apart | {i['count']} ({i['hidden']} more hid a wrong claim and count as wrong) |",
             f"| Valid UX findings | {u['valid']} of {u['claims']} |",
             f"| Severity within one level | {s['within_one_level']} of {s['compared']} |"]
    if r.get("coverage"):
        lines += [f"| {name.capitalize()} tested | {x['tested']} of {x['total']} ({pct(x['ratio'])}) |"
                  for name, x in r["coverage"].items()]
    if r["usage_per_confirmed_defect"]:
        lines.append("| Usage per confirmed defect | " + ", ".join(
            f"{k} {v:,.0f}" for k, v in sorted(r["usage_per_confirmed_defect"].items())) + " |")
    lines += [f"| Category {k} | {v['detected']} of {v['seeded']} detected, {v['reproduced']} reproduced |"
              for k, v in r["by_category"].items()]
    return [*lines, ""]


def total_to_markdown(results: list[dict[str, Any]], totals: dict[str, Any], absent: list[str]) -> str:
    lines = ["# OmniQA benchmark: all applications", "",
             "| Application | Mode | Detected | Reproduced | Precision | False alarms on the twin | Gate |",
             "| --- | --- | --- | --- | --- | --- | --- |"]
    for r in sorted(results, key=lambda x: (x["application"], x["mode"])):
        gate = "failed" if r["gate_failures"] else "passed"
        if r["mode"] == "twin":
            lines.append(f"| {r['application']} | twin | | | | {r['false_alarms']['count']} | {gate} |")
        else:
            d = r["defects"]
            lines.append(f"| {r['application']} | {r['mode']} | {d['detected']} of {d['seeded']} | {d['reproduced']} | "
                         f"{pct(r['claims']['precision'])} | | {gate} |")
    lines.append("")
    for mode, t in totals.items():
        if mode == "twin":
            lines += [f"**twin**: {t['count']} false alarms ({t['firm']} firm) on {t['applications']} applications; "
                      f"{t['of_fixed_defects']} claim a defect that is fixed.", ""]
            continue
        lines += [f"**{mode}**: recall {pct(t['recall'])} ({t['detected']} of {t['seeded']}), reproduced "
                  f"{pct(t['reproduced_ratio'])}, precision {pct(t['precision'])} of {t['claims']} claims, "
                  f"{t['improvements']} improvements apart.",
                  "By category: " + ", ".join(f"{k} {pct(v['ratio'])}" for k, v in t["by_category"].items()) + ".",
                  f"Told apart from the corrected twin: {t['told_apart']['not_claimed_on_twin']} of "
                  f"{t['told_apart']['detected']} detections.", ""]
    if absent:
        lines += ["**No result, so not part of the totals:** " + ", ".join(absent), ""]
    return "\n".join(lines)


def to_markdown(mode: str, r: dict[str, Any], failures: list[str]) -> str:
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
        *_more(r),
        f"Missed features: {', '.join(f['missed']) or 'none'}", "",
        f"Missed defects: {', '.join(d['missed']) or 'none'}", "",
        "## Findings that match no seeded defect", "",
        "Counted as false positives. Check them by hand: one may be a real defect that nobody seeded.", "",
        *([f"- {x['title']} ({x['classification']}{', decoy ' + x['decoy'] if x['decoy'] else ''})" for x in fp["items"]]
          or ["None"]), "",
    ]
    return "\n".join(lines)
