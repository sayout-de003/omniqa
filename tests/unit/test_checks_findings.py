"""How the results of the checks are judged."""

import pytest
from omniqa.modules.checks.service import checked_output
from omniqa.modules.defect_intelligence.classify import judge_observation


def test_a_static_match_is_never_confirmed():
    v = judge_observation("static_rule", "critical", "deterministic", "high")
    assert v.classification == "potential_bug" and v.confidence != "high"
    assert judge_observation("static_rule", "low", "correlated", "low").confidence == "low"


@pytest.mark.parametrize(("kind", "classification"), [
    ("orphaned_rows", "confirmed_bug"), ("possible_orphaned_rows", "potential_bug"), ("duplicate_rows", "potential_bug"),
    ("load_threshold", "performance_degradation"), ("vulnerable_dependency", "security_vulnerability"),
    ("schema_drift", "configuration_issue")])
def test_every_kind_has_its_own_judgement(kind, classification):
    assert judge_observation(kind, "high", "deterministic").classification == classification


def test_output_without_the_agreed_shape_is_refused():
    checked_output({"observations": [], "metrics": {}, "problems": {}})
    for bad in ({}, {"observations": [{}] * 501, "metrics": {}}, {"observations": [], "metrics": []},
                {"observations": [{"kind": 1}], "metrics": {}}):
        with pytest.raises(ValueError):
            checked_output(bad)
