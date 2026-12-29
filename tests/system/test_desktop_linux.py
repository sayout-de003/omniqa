"""The real driver against a real GTK app on a virtual X display. Started by .github/workflows/desktop.yml.

It moves the pointer and types, so it runs only when OMNIQA_DESKTOP_SMOKE is set, and never on macOS or Windows.
"""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import ExecuteScenarioInput, JobPolicy, ScenarioResult

APP = str(Path(__file__).with_name("greeter_gtk.py"))
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not os.environ.get("OMNIQA_DESKTOP_SMOKE"), reason="needs the virtual display of CI")


def run(*steps, allowed=(APP,)):
    from omniqa_worker.desktop.handler import execute_scenario

    uploads = []

    def upload(**meta):
        uploads.append(meta)
        return f"ev_{len(uploads)}"

    ctx = SimpleNamespace(
        input=ExecuteScenarioInput(base_url="", scenario_execution_id="exec_1", scenario={
            "key": "greeter", "title": "Greeter", "category": "functional", "adapter": "desktop",
            "steps": [{"title": "Start", "do": {"action": "launch_app", "app": APP}}, *steps]}),
        policy=JobPolicy(network={"allowed_hosts": []}, allowed_apps=list(allowed)), accounts=[], usage={},
        event=lambda *a, **k: print(a, k), upload=upload, check_cancelled=lambda: None,
        live=SimpleNamespace(show=lambda *a, **k: None))
    result = ScenarioResult.model_validate(execute_scenario(ctx))
    print(result.model_dump_json(indent=1))
    return result, uploads


def step(title, action, *assertions, **do):
    return {"title": title, "do": {"action": action, **do}, "assertions": list(assertions)}


def button(name):
    return {"role": "button", "name": name}


def test_types_clicks_and_reads_the_answer():
    result, uploads = run(
        step("Enter a name", "fill", {"kind": "element_visible", "target": button("Greet")},
             target={"role": "textbox", "name": "Your name"}, value="Zoë Ångström"),
        step("Loud", "set_checked", target={"role": "checkbox", "name": "Loud"}, checked=True),
        step("Greet", "click", {"kind": "text_visible", "value": "HELLO ZOË ÅNGSTRÖM"}, {"kind": "state_changed"},
             target=button("Greet")),
    )
    assert result.status == "passed", result.summary
    shots = [u for u in uploads if u["type"] == "screenshot"]
    assert len(shots) == 4 and all(u["data"].startswith(b"\x89PNG") for u in shots)


def test_a_wrong_expectation_fails():
    result, _ = run(step("Greet", "click", {"kind": "text_visible", "value": "Goodbye"}, target=button("Greet")))
    assert (result.status, result.failure_classification) == ("failed", "application_failure")


def test_a_crash_is_found():
    result, _ = run(step("Crash", "click", target=button("Crash")))
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    assert "SIGABRT" in result.summary


def test_only_allowed_apps_start():
    result, _ = run(allowed=["/usr/bin/true"])
    assert (result.status, result.failure_classification) == ("blocked", "policy_blocked")
