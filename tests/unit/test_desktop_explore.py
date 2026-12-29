"""Exploring a desktop app against the stand-in driver, and the scenarios that come out of it."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from omniqa.modules.scenarios.desktop import generate
from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.protocol import DesktopDiscoverInput, JobPolicy
from omniqa_worker.desktop import explore
from omniqa_worker.desktop.driver import DesktopDriver
from omniqa_worker.errors import PolicyBlocked
from omniqa_worker.mobile import explore as shared

FAKE = Path(__file__).with_name("fake_desktop_driver.py")


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(shared, "SETTLE_SECONDS", 0.4)


def walk(tmp_path, app="greeter", **policy):
    log, stored, shown = tmp_path / "ops.log", [], []
    log.touch()
    ctx = SimpleNamespace(
        input=DesktopDiscoverInput(app_id=app), usage={}, check_cancelled=lambda: None, remaining_seconds=lambda: 500,
        policy=JobPolicy(network={"allowed_hosts": []}, **{"allowed_apps": ["greeter"], **policy}), event=lambda *a, **k: None,
        upload=lambda **k: "ev_shot", upload_json=lambda type, value, label: stored.append(value.model_dump_json()) or "ev_bundle",
        live=SimpleNamespace(show=lambda *a, **k: shown.append(k)))
    out = explore.discover(ctx, lambda tick: DesktopDriver([sys.executable, str(FAKE), str(log)], tick=tick))
    assert out["bundle_evidence_id"] == "ev_bundle" and shown
    return DiscoveryBundle.model_validate_json(stored[0]), [json.loads(x) for x in log.read_text().splitlines()]


def test_it_clicks_what_is_safe_and_records_a_crash(tmp_path):
    bundle, ops = walk(tmp_path, budget={"max_actions": 2})  # before the button that makes the stand-in hang
    clicked = [o["control"]["name"] for o in ops if o["op"] == "click"]
    assert "Greet" in clicked and "Crash" in clicked
    assert "Greet again" not in clicked and "Twin" not in clicked  # disabled, and not to be told apart
    crash = next(o for o in bundle.observations if o.key == "desktop.crash:/:crash")
    assert crash.kind == "app_crash" and crash.reproduction == ["Start the app", "Click Crash"]
    specs = generate(bundle)
    keys = {s.key for s in specs}
    assert {"obs.desktop.crash:/:crash", "desktop.greeter.launch"} <= keys
    assert all(s.adapter == "desktop" for s in specs) and not any(k.endswith(".crash") and ".click." in k for k in keys)


def test_observe_mode_only_looks(tmp_path):
    bundle, ops = walk(tmp_path, autonomy="observe")
    assert len(bundle.pages) == 1 and not [o for o in ops if o["op"] in ("click", "fill", "press")]


def test_an_app_that_was_not_allowed_is_never_started(tmp_path):
    with pytest.raises(PolicyBlocked):
        walk(tmp_path, app="other")
    assert (tmp_path / "ops.log").read_text() == ""


@pytest.mark.parametrize("name", ["Save as…", "Open file", "Delete", "Print", "Install update", "Quit"])
def test_what_could_harm_is_left_alone(name):
    assert explore.RiskyHere.search(name)


def test_the_window_frame_is_not_part_of_the_app():
    assert explore.FRAME.fullmatch("close button") and explore.FRAME.fullmatch("Minimize") and not explore.FRAME.fullmatch("Close account")
