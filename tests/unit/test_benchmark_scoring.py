import importlib.util
import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
APP = ROOT / "samples/buggyshop"
spec = importlib.util.spec_from_file_location("scoring", ROOT / "tests/acceptance/scoring.py")
scoring = importlib.util.module_from_spec(spec)
sys.modules["scoring"] = scoring
spec.loader.exec_module(scoring)
MANIFEST = yaml.safe_load((ROOT / "tests/acceptance/buggyshop_manifest.yaml").read_text())


def claim(**kw):
    return scoring.Claim(**{"id": "find_1", "title": "", "classification": "confirmed_bug"} | kw)


def run(claims, **kw):
    args = {"app_root": APP, "features": [], "exercised_feature_ids": set(), "first": {}, "repeat": {}, "usage": {}}
    return scoring.score(MANIFEST, claims=claims, **args | kw)


def test_manifest_anchors_exist_once_and_ids_are_unique():
    for d in MANIFEST["defects"]:
        for s in d["source"]:
            assert (APP / s["path"]).read_text().count(s["anchor"]) == 1, d["id"]
    ids = [x["id"] for k in ("defects", "decoys", "features") for x in MANIFEST[k]]
    assert len(ids) == len(set(ids))


def test_the_sample_app_does_not_mention_its_defects():
    for f in APP.rglob("*"):
        if f.is_file() and f.suffix in {".py", ".js", ".html", ".md", ".css", ".toml", ".txt"}:
            hit = re.search(r"\b(bug|defect|seeded defect|todo|fixme|intentional|vulnerab\w*|broken)\b", f.read_text(), re.I)
            assert hit is None, f"{f}: {hit}"


def test_a_match_needs_the_route_and_the_text():
    ok = claim(title="Broken link returns 404", page_url="http://127.0.0.1:8600/help/shipping-times")
    r = run([ok, claim(id="find_2", title="Broken link returns 404", page_url="http://127.0.0.1:8600/pricing")])
    assert list(r["defects"]["matches"]) == ["D09"]
    assert r["false_positives"]["count"] == 1
    assert r["false_positives"]["precision"] == 0.5


def test_a_decoy_is_a_false_positive_and_an_unverified_note_is_not():
    decoy = claim(title="Print button has no effect", page_url="/products")
    note = claim(id="find_2", title="Print button has no effect", page_url="/products", classification="unverified")
    r = run([decoy, note])
    assert r["false_positives"]["decoys_hit"] == ["C02"]
    assert r["false_positives"]["count"] == 1
    assert r["defects"]["detected"] == 0


def test_method_is_part_of_the_match():
    rule = {"route": "/api/products", "text": "500", "method": "POST"}
    assert scoring.matches(claim(title="POST /api/products returns 500"), rule)
    assert not scoring.matches(claim(title="GET /api/products returns 500"), rule)


@pytest.mark.parametrize(("ref", "correct"), [
    ({"path": "stockroom/templates/help.html", "line_start": 7}, True),
    ({"path": "stockroom/templates/help.html", "line_start": 1, "line_end": 900}, False),
    ({"path": "stockroom/pages.py", "line_start": 1}, False),
])
def test_source_references(ref, correct):
    c = claim(title="404", page_url="/help/shipping-times", source_refs=[ref])
    assert run([c])["source_references"] == {"checked": 1, "correct": int(correct), "ratio": float(correct)}


def test_blocked_scenarios_do_not_count_as_reproducible():
    r = run([], first={"a": "passed", "b": "failed", "c": "blocked"}, repeat={"a": "passed", "b": "passed", "c": "blocked"})
    assert r["scenarios"] == {"executed": 3, "compared": 2, "same_result": 1, "blocked": 1, "ratio": 0.5}


def test_the_gate_fails_on_an_unmeasured_value():
    r = run([])
    assert scoring.check_gate(r, {"scenarios.ratio": {"min": 0.9}}) == ["scenarios.ratio could not be measured"]
    assert scoring.check_gate(r, {"false_positives.count": {"max": 0}}) == []
    assert "Gate: passed" in scoring.to_markdown("black_box", r, [])


def test_every_gate_rule_names_a_measurement():
    r = run([])
    for rules in yaml.safe_load((ROOT / "tests/acceptance/gate.yaml").read_text()).values():
        scoring.check_gate(r, rules)
