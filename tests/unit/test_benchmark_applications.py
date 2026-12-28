"""The exam itself: hidden manifests, corrected twins and gates fit the applications they belong to."""

import ast
import json
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "tests/acceptance"))
import scoring  # noqa: E402
from applications import APPLICATIONS, commit, prepare  # noqa: E402

NEW = [a for a in APPLICATIONS.values() if a.key != "buggyshop"]
each = pytest.mark.parametrize("app", NEW, ids=lambda a: a.key)


def manifest(app):
    return yaml.safe_load(app.manifest.read_text())


def example(defect, **kw):
    return scoring.Claim(**{"id": f"find_{defect['id']}", "classification": "confirmed_bug", "severity": defect["severity"],
                            "reproduced_count": 1, "attempted_count": 1} | defect["example"] | kw)


@each
def test_the_manifest_is_complete(app):
    m = manifest(app)
    assert m["application"] == app.key
    ids = [x["id"] for k in ("defects", "decoys", "features", "rules", "transitions", "workflows") for x in m[k]]
    assert len(ids) == len(set(ids))
    known = {d["id"] for d in m["defects"]}
    for d in m["defects"]:
        assert d["category"] in {"technical", "business", "ux", "data"}, d["id"]
        assert d["severity"] in {"low", "medium", "high", "critical"}, d["id"]
        assert d["source"], d["id"]
        for s in d["source"]:
            assert (app.source / s["path"]).read_text().count(s["anchor"]) == 1, (d["id"], s)
    for x in m["rules"] + m["transitions"]:
        assert set(x.get("defects", [])) <= known, x["id"]
    patterns = [p for d in m["defects"] + m["decoys"] for k, v in d["match"].items() if k != "method"
                for p in (v if isinstance(v, list) else [v])]
    patterns += [f["pattern"] for f in m["features"]] + [p for r in m["rules"] for p in r["patterns"]]
    patterns += [p for x in m["transitions"] + m["workflows"] for p in x["steps"]]
    for p in patterns:
        re.compile(p)


@each
def test_every_defect_has_a_proof_and_every_proof_a_defect(app):
    proofs = (app.source / "tests/hidden/test_proofs.py").read_text()
    assert sorted(re.findall(r'@proves\("(\w+)"\)', proofs)) == sorted(d["id"] for d in manifest(app)["defects"])


@each
def test_a_well_written_finding_matches_and_a_vague_one_does_not(app):
    m = manifest(app)
    for d in m["defects"]:
        hits = [x["id"] for x in m["defects"] if scoring.matches(example(d), x["match"])]
        assert d["id"] in hits and len(hits) <= 2, (d["id"], hits)
        vague = example(d, title="Something is wrong on this page", actual="It does not work as expected")
        assert not any(scoring.matches(vague, x["match"]) for x in m["defects"]), d["id"]
        elsewhere = example(d, page_url="/somewhere/else")
        assert not scoring.matches(elsewhere, d["match"]), d["id"]


@each
@pytest.mark.parametrize("variant", ["exam", "twin"])
def test_a_copy_holds_the_application_alone(app, variant, tmp_path):
    copy = prepare(app, tmp_path / "copy", variant)
    files = [f for f in copy.rglob("*") if f.is_file()]
    assert files and not any("hidden" in f.parts or f.suffix in {".patch", ".rej", ".orig"} for f in files)
    for f in files:
        if f.suffix == ".py":
            ast.parse(f.read_text())
        # Neither variant may say what it is.
        hit = re.search(r"\b(bugs?|buggy|defects?|fixme|intentional(ly)?|vulnerab\w*|broken|twin|exam|benchmark|omniqa|manifest|proves)\b",
                        f.read_text(), re.IGNORECASE)
        assert hit is None, f"{f.relative_to(copy)}: {hit}"
    changed = [f for f in files if not (app.source / f.relative_to(copy)).exists()
               or (app.source / f.relative_to(copy)).read_bytes() != f.read_bytes()]
    assert bool(changed) == (variant == "twin")


@each
def test_both_variants_have_the_same_documentation(app, tmp_path):
    twin = prepare(app, tmp_path / "twin", "twin")
    for name in ("README.md", f"{app.package}/templates/help.html"):
        assert (twin / name).read_text() == (app.source / name).read_text()


def test_the_repository_of_a_copy_is_neutral(tmp_path):
    import subprocess

    app = NEW[0]
    copy = prepare(app, tmp_path / "copy", "twin")
    commit(app, copy)
    log = subprocess.run(["git", "log", "--format=%an %ae %s"], cwd=copy, capture_output=True, text=True, check=True).stdout
    assert log.strip() == f"{app.title} dev@{app.package}.test {app.title} {app.version}"


def test_an_application_without_a_twin_says_so(tmp_path):
    with pytest.raises(ValueError, match="no variant twin"):
        prepare(APPLICATIONS["buggyshop"], tmp_path / "copy", "twin")


def full_result(app):
    m = manifest(app)
    r = scoring.score(m, app_root=app.source, claims=[example(d) for d in m["defects"]], features=[],
                      exercised_feature_ids=set(), first={}, repeat={}, usage={"api_requests": 420.0})
    r["coverage"] = scoring.score_coverage(m, rules=[], executions=[], transitions_seen=[], detected=set(r["defects"]["matches"]))
    return r


@each
def test_perfect_findings_get_a_perfect_score(app):
    m, r = manifest(app), full_result(app)
    assert r["defects"]["detected_ratio"] == r["defects"]["reproduced_ratio"] == r["claims"]["precision"] == 1
    assert r["severity"]["ratio"] == 1
    assert set(r["by_category"]) == {"technical", "business", "ux", "data"}
    assert r["usage_per_confirmed_defect"] == {"api_requests": round(420 / len(m["defects"]), 1)}


@each
def test_every_gate_names_a_measurement(app):
    gates = yaml.safe_load((ROOT / "tests/acceptance/gate_applications.yaml").read_text())
    assert set(gates) == set(scoring.MODES)
    r = full_result(app)
    for mode in ("black_box", "white_box"):
        scoring.check_gate(r, gates[mode])
    assert scoring.check_gate(scoring.score_twin(manifest(app), [], {}), gates["twin"]) == []


def test_the_workflows_know_every_application():
    names = [a.key for a in APPLICATIONS.values()]
    benchmark = (ROOT / ".github/workflows/benchmark.yml").read_text()
    assert benchmark.count(json.dumps(names, separators=(",", ":"))) == 2
    assert "pull_request" not in benchmark
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    assert ci["jobs"]["samples"]["strategy"]["matrix"]["application"] == [a.key for a in NEW]
