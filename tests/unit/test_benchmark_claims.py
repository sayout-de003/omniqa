"""Scoring of claims, advice, coverage and twins, on a small manifest of its own."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "tests/acceptance"))
import brain  # noqa: E402
import scoring  # noqa: E402

MANIFEST = {
    "application": "sample",
    "defects": [
        {"id": "A", "category": "business", "severity": "high", "source": [],
         "match": {"route": "/bills", "text": "total", "all": ["(wrong|differs)", "tax"]}},
        {"id": "B", "category": "ux", "severity": "low", "source": [], "match": {"route": "/bills", "text": "label"}},
        {"id": "C", "category": "ux", "severity": "low", "source": [], "match": {"route": "/bills", "text": "contrast"}},
    ],
    "decoys": [{"id": "X", "match": {"route": "/bills", "text": "read-only"}}],
    "features": [],
    "rules": [{"id": "R1", "patterns": ["total", "tax"]}, {"id": "R2", "patterns": ["bill", "once"], "defects": ["A"]}],
    "transitions": [
        {"id": "T1", "entity": "bill", "from": "open", "to": "paid", "steps": ["POST /bills 201", "POST /bills/[^/ ]+/pay 20"]},
        {"id": "T2", "entity": "bill", "from": "paid", "to": "void", "steps": ["POST /bills/[^/ ]+/void 20"]}],
    "workflows": [{"id": "W1", "steps": ["POST /bills 201", "GET /bills"]}],
}


def claim(title, classification="confirmed_bug", **kw):
    return scoring.Claim(**{"id": title[:12], "title": title, "classification": classification, "page_url": "/bills"} | kw)


def score(*claims, **usage):
    return scoring.score(MANIFEST, app_root=Path("."), claims=list(claims), features=[], exercised_feature_ids=set(), first={},
                         repeat={}, usage=usage)


def test_all_patterns_are_needed():
    assert score(claim("The total is wrong, tax is missing"))["defects"]["detected"] == 1
    assert score(claim("The total is wrong"))["defects"]["detected"] == 0


def test_advice_is_counted_apart():
    r = score(claim("Explain the abbreviations", "improvement", severity="low"), claim("The total is wrong without tax"))
    assert r["improvements"]["count"] == 1
    assert (r["claims"]["count"], r["claims"]["precision"]) == (1, 1)
    # The older measure stays as strict as it was.
    assert r["false_positives"]["precision"] == 0.5


@pytest.mark.parametrize("hidden", [
    claim("The export is broken", "improvement", severity="low"),
    claim("Rethink the export", "improvement", severity="high"),
    claim("Make the read-only view editable", "improvement", severity="low"),
])
def test_a_wrong_claim_cannot_hide_as_an_improvement(hidden):
    r = score(hidden)
    assert (r["improvements"]["count"], r["improvements"]["hidden"]) == (0, 1)
    assert r["claims"] == {"count": 1, "wrong": 1, "precision": 0}
    assert scoring.score_twin(MANIFEST, [hidden], {})["false_alarms"]["count"] == 1


def test_calling_a_defect_an_improvement_earns_nothing():
    r = score(claim("The total differs, tax is missing", "improvement", severity="low"))
    assert r["defects"]["detected"] == 0
    assert r["improvements"]["understated"][0]["defects"] == ["A"]


def test_calling_a_defect_intended_is_wrong():
    r = score(claim("The total differs by the tax", "expected_behavior"))
    assert r["defects"]["detected"] == 0
    assert r["claims"]["wrong"] == r["false_positives"]["count"] == 1
    assert score(claim("The bill is read-only", "expected_behavior"))["claims"]["count"] == 0


def test_a_finding_that_fits_everything_is_too_vague():
    r = score(claim("The total is wrong, tax, label and contrast too"))
    assert r["defects"]["detected"] == 0
    assert r["claims"]["wrong"] == r["false_positives"]["count"] == 1


def test_ux_findings_and_severity():
    r = score(claim("The label is unclear", "ux_concern", severity="critical"), claim("Too many colours", "ux_concern"))
    assert r["ux"] == {"claims": 2, "valid": 1, "ratio": 0.5}
    assert r["severity"] == {"compared": 1, "within_one_level": 0, "ratio": 0}
    assert r["by_category"]["ux"]["detected"] == 1


def test_usage_per_confirmed_defect_needs_a_reproduction():
    text = "The total is wrong without tax"
    assert score(claim(text), api_requests=100.0)["usage_per_confirmed_defect"] is None
    assert score(claim(text, reproduced_count=2), api_requests=100.0)["usage_per_confirmed_defect"] == {"api_requests": 100}


def coverage(**kw):
    return scoring.score_coverage(MANIFEST, **{"rules": [], "executions": [], "transitions_seen": [], "detected": set()} | kw)


def test_a_known_rule_is_not_a_tested_rule():
    rule = {"key": "formula:bill.total", "statement": "The total includes tax", "definition": {}, "last_result": "not_tested"}
    r = coverage(rules=[rule])["rules"]
    assert (r["known"], r["tested"]) == (1, 0)
    assert coverage(rules=[rule | {"last_result": "blocked"}])["rules"]["tested"] == 0
    assert coverage(rules=[rule | {"last_result": "held"}])["rules"]["missed"] == ["R2"]
    assert coverage(detected={"A"})["rules"]["missed"] == ["R1"]


def test_steps_count_in_their_order_and_with_their_status():
    lines = scoring.execution_lines({"requests": [
        {"method": "POST", "route": "http://127.0.0.1:8600/bills", "status": 201},
        {"method": "POST", "route": "/bills/{id}/pay", "status": 200}, {"method": "GET", "route": "/bills", "status": 200}]})
    assert lines[0] == "POST /bills 201"
    r = coverage(executions=[lines])
    assert (r["transitions"]["missed"], r["workflows"]["ratio"]) == (["T2"], 1)
    assert coverage(executions=[lines[::-1]])["workflows"]["tested"] == 0
    assert coverage(executions=[[lines[0]], [lines[2]]])["workflows"]["tested"] == 0
    assert coverage(transitions_seen=[["bills", "paid", "void"]])["transitions"]["missed"] == ["T1"]
    assert scoring.execution_lines(None) == []


def result(mode, application="sample", **kw):
    base = {"application": application, "mode": mode, "gate_failures": []}
    return base | kw


def test_totals_add_up_and_compare_with_the_twin():
    found = claim("The total is wrong without tax", reproduced_count=1)
    exam = result("white_box", **score(found, claim("The label is unclear"), api_requests=10.0))
    other = result("white_box", "other", **score(api_requests=30.0))
    twin = result("twin", **scoring.score_twin(MANIFEST, [claim("The label is unclear")], {}))
    totals = scoring.total([exam, other, twin])
    t = totals["white_box"]
    assert (t["seeded"], t["detected"], t["recall"], t["reproduced"]) == (6, 2, 0.333, 1)
    assert t["told_apart"] == {"detected": 2, "not_claimed_on_twin": 1}
    assert t["usage_per_confirmed_defect"] == {"api_requests": 40}
    assert totals["twin"]["of_fixed_defects"] == 1
    text = scoring.total_to_markdown([exam, other, twin], totals, ["sample black_box"])
    assert "No result, so not part of the totals:** sample black_box" in text
    assert "Told apart from the corrected twin: 1 of 2" in text


def test_reports_can_be_written():
    r = score(claim("The total is wrong without tax", reproduced_count=1), api_requests=5.0) | {"coverage": coverage()}
    text = scoring.to_markdown("sample, white_box", r, [])
    assert "Workflows tested | 0 of 1" in text and "Usage per confirmed defect" in text
    assert "False alarms | 0" in scoring.twin_to_markdown("sample", scoring.score_twin(MANIFEST, [], {}), [])


def test_the_steps_of_a_run_with_claude():
    right = claim("The total differs, tax is missing", "potential_bug")
    wrong = claim("The page is slow", "potential_bug")
    r = scoring.stage(MANIFEST, [right, wrong])
    assert (r["detected"], r["seeded"], r["count"], r["precision"]) == (1, 3, 2, 0.5)
    text = scoring.stages_to_markdown({"OmniQA alone": r}, False)
    assert "| OmniQA alone | 1 of 3 | 2 | 50% |" in text and "1 of 3" not in scoring.stages_to_markdown({"OmniQA alone": r}, True)


def test_the_checker_removes_only_what_it_holds_for_no_defect():
    def finding(*leanings):
        return {"verification": {"reviews": [{"leaning": x} for x in leanings]}}

    found = [{"verification": {}}, finding("defect", "not_a_defect"), finding("not_a_defect", "defect"), finding("unclear")]
    assert brain.kept(found) == [found[0], found[1], found[3]]


def test_claude_gets_no_shell_and_no_way_to_the_answers():
    argv = brain.command("t", Path("m.json"), source=True, model="", budget=5)
    tools = argv[argv.index("--tools") + 1].split(",")
    assert not {"Bash", "WebFetch", "WebSearch", "Write", "Edit"} & set(tools) and {"--restricted", "--strict-mcp-config", "--bare"} <= set(argv)
    assert "seeded" not in brain.TASK and not any(x.endswith("approve") for x in brain.MAY)
    assert brain.answer("")["is_error"] and brain.answer('noise\n{"is_error": false}') == {"is_error": False}
