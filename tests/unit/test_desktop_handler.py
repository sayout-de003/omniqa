import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import Account, ExecuteScenarioInput, JobPolicy, ScenarioResult
from omniqa_worker.desktop import handler
from omniqa_worker.desktop.driver import DesktopDriver, DriverError

FAKE = Path(__file__).with_name("fake_desktop_driver.py")


class Context:
    def __init__(self, tmp_path, steps, *, policy=None, cancel_when=None, args=(), **spec):
        self.log = tmp_path / "ops.log"
        self.log.touch()
        self.args = args
        self.input = ExecuteScenarioInput(base_url="", scenario_execution_id="exec_1", scenario={
            "key": "k", "title": "t", "category": "functional", "adapter": "desktop", "steps": steps, **spec})
        self.policy = JobPolicy(network={"allowed_hosts": []}, **({"allowed_apps": ["greeter"]} | (policy or {})))
        self.accounts = [Account(role="clerk", username="ann", password="s3cret-pw")]
        self.usage, self.uploads, self.events, self.cancel_when = {}, [], [], cancel_when
        self.live = SimpleNamespace(show=lambda *a, **k: None)

    def ops(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def event(self, type, message, **data):
        self.events.append((type, message, data))

    def upload(self, **meta):
        self.uploads.append(meta)
        return f"ev_{len(self.uploads)}"

    def check_cancelled(self):
        if self.cancel_when and any(self.cancel_when(o) for o in self.ops()):
            raise InterruptedError("cancelled")

    def run(self):
        def make(tick):
            return DesktopDriver([sys.executable, str(FAKE), str(self.log), *self.args], tick=tick)

        return ScenarioResult.model_validate(handler.execute_scenario(self, make))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(handler, "ASSERT_SECONDS", 0.1)
    monkeypatch.setattr(handler, "FIND_SECONDS", 0.1)
    monkeypatch.setattr(handler, "CRASH_WATCH_SECONDS", 0.5)


def step(action, *assertions, **do):
    return {"title": action, "do": {"action": action, **do}, "assertions": list(assertions)}


def button(name):
    return {"role": "button", "name": name}


LAUNCH = step("launch_app", app="greeter")


def test_a_scenario_passes_with_evidence(tmp_path):
    ctx = Context(tmp_path, [
        LAUNCH,
        step("fill", target={"label": "your name"}, value="Ada"),
        step("click", {"kind": "text_visible", "value": "hello ada"}, {"kind": "state_changed"},
             {"kind": "element_enabled", "target": button("Greet")}, target=button("Greet")),
        step("extract", var="greeting", source="text", expression="text=Hello Ada"),
        step("press", {"kind": "text_absent", "value": "error"}, key="Enter"),
    ])
    result = ctx.run()
    assert result.status == "passed", result.summary
    assert [s.status for s in result.steps] == ["passed"] * 5
    assert {u["type"] for u in ctx.uploads} == {"screenshot", "console_log"}
    assert ctx.usage["desktop_seconds"] > 0
    assert ctx.ops()[-1]["op"] == "quit"


def test_a_failed_check_is_an_application_failure(tmp_path):
    result = Context(tmp_path, [LAUNCH, step("click", {"kind": "text_visible", "value": "Goodbye"},
                                             target=button("Greet"))]).run()
    assert (result.status, result.failure_classification) == ("failed", "application_failure")


def test_a_crash_fails_even_without_assertions(tmp_path):
    result = Context(tmp_path, [LAUNCH, step("click", target=button("Crash")), step("press", key="Enter")]).run()
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    assert "exit code 3" in result.summary and result.steps[2].status == "skipped"


def test_a_crash_shortly_after_the_last_step_fails(tmp_path):
    result = Context(tmp_path, [LAUNCH, step("click", target=button("Crash soon"))]).run()
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    assert "SIGABRT" in result.summary and result.steps[1].status == "failed"


@pytest.mark.parametrize(("steps", "failure"), [
    ([step("navigate", url="/")], "test_defect"),
    ([step("http_request", method="GET", url="/")], "test_defect"),
    ([step("login", role="clerk")], "test_defect"),
    ([step("click", target={"css": "#save"})], "test_defect"),
    ([step("click", target=button("Twin"))], "test_defect"),
    ([step("click", target=button("Nowhere"))], "test_defect"),
    ([step("press", {"kind": "no_server_error"}, key="Enter")], "test_defect"),
    ([step("press", {"kind": "element_visible", "target": {"css": "#x"}}, key="Enter")], "test_defect"),
    ([step("extract", var="v", source="text", expression="textbox=PIN")], "test_defect"),
])
def test_what_a_desktop_cannot_do_is_blocked_and_never_passed(tmp_path, steps, failure):
    result = Context(tmp_path, [LAUNCH, *steps]).run()
    assert (result.status, result.failure_classification) == ("blocked", failure)


def test_absence_is_not_claimed_when_the_app_could_not_be_read_fully(tmp_path):
    result = Context(tmp_path, [LAUNCH, step("press", {"kind": "text_absent", "value": "zzz"}, key="Enter")],
                     args=["--truncated"]).run()
    assert result.status == "blocked" and result.assertions[0].passed is None


@pytest.mark.parametrize(("policy", "spec"), [
    ({"allowed_apps": []}, {}),
    ({"autonomy": "observe"}, {"mutates_state": True}),
    ({}, {"destructive": True}),
])
def test_policy_blocks_before_the_driver_starts(tmp_path, policy, spec):
    ctx = Context(tmp_path, [LAUNCH], policy=policy, **spec)
    result = ctx.run()
    assert (result.status, result.failure_classification) == ("blocked", "policy_blocked")
    assert ctx.ops() == []


def test_an_app_off_the_list_is_never_started(tmp_path):
    ctx = Context(tmp_path, [step("launch_app", app="terminal")])
    assert ctx.run().failure_classification == "policy_blocked"
    assert "launch" not in [o["op"] for o in ctx.ops()]


def test_a_missing_app_is_an_environment_problem(tmp_path):
    ctx = Context(tmp_path, [step("launch_app", app="missing")], policy={"allowed_apps": ["missing"]})
    assert ctx.run().failure_classification == "environment_failure"


def test_credentials_reach_the_field_but_no_event_or_result(tmp_path):
    ctx = Context(tmp_path, [
        LAUNCH, step("fill", {"kind": "text_visible", "value": "{{account.password}}x"},
                     target={"label": "Your name"}, value="{{account.password}}")], user_role="clerk")
    result = ctx.run()
    assert any(o.get("text") == "s3cret-pw" for o in ctx.ops())
    assert "s3cret-pw" not in result.model_dump_json() + repr(ctx.events)


def test_cancelling_stops_the_action_that_is_running(tmp_path):
    ctx = Context(tmp_path, [LAUNCH, step("click", target=button("Hang"))], cancel_when=lambda o: o["op"] == "click")
    with pytest.raises(InterruptedError):
        ctx.run()
    assert [o["op"] for o in ctx.ops()][-2:] == ["stop", "quit"]


def test_a_dead_driver_is_reported(tmp_path):
    driver = DesktopDriver([sys.executable, "-c", "import sys; sys.exit('no display')"])
    with pytest.raises(DriverError, match="no display") as e:
        driver.call("init", allowed_apps=["x"])
    assert e.value.code == "helper_failed"
    driver.close()


def test_the_driver_process_does_not_inherit_worker_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIQA_CLOUD_WORKER_KEY", "k" * 40)
    driver = DesktopDriver([sys.executable, "-c",
                            "import os,sys; sys.exit('leak' if 'OMNIQA_CLOUD_WORKER_KEY' in os.environ else 'clean')"])
    with pytest.raises(DriverError, match="clean"):
        driver.call("init", allowed_apps=["x"])
    driver.close()
