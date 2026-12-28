import pytest
from omniqa.modules.defect_intelligence import classify
from omniqa.modules.defect_intelligence.compatibility import browser_of, config_for
from omniqa.modules.test_runs.router import RunConfig
from omniqa_contracts.enums import FindingClassification as F
from pydantic import ValidationError


def test_browser_of_a_purpose():
    assert browser_of("compat:firefox") == "firefox" and browser_of("recheck:webkit") == "webkit"
    assert [browser_of(p) for p in ("test", "reproduce", "compat:netscape", "test:firefox")] == [None] * 4


def test_a_finding_is_repeated_in_its_own_browser():
    assert config_for("compat:firefox:form./a.create.valid", "s1") == {"compatibility": {"browsers": ["firefox"], "scenario_ids": ["s1"]}}
    assert config_for("flaky:compat:webkit:x", "s1")["compatibility"]["browsers"] == ["webkit"]
    assert config_for("form./a.create.valid", "s1") == {} and config_for("compat:", "s1") == {}


@pytest.mark.parametrize("bad", [
    {"compatibility": {"browsers": []}}, {"compatibility": {"browsers": ["chromium"]}}, {"compatibility": {"browsers": ["firefox"], "speed": 1}},
    {"visual": {"themes": []}}, {"visual": {"components": [""]}}, {"exploration_mode": "post_deployment"}])
def test_run_configuration_is_strict(bad):
    with pytest.raises(ValidationError):
        RunConfig.model_validate(bad)


def test_only_a_measured_keyboard_trap_is_a_confirmed_accessibility_defect():
    assert classify._BY_OBSERVATION["focus_trap"] == F.ACCESSIBILITY_DEFECT
    assert not {"keyboard_unreachable", "focus_not_visible", "dialog_focus", "dialog_escape", "motion_not_reduced"} & classify._BY_OBSERVATION.keys()
