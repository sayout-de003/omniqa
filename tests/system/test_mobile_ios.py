"""The real worker, Appium and a small SwiftUI app on a simulator. Started by hand in .github/workflows/mobile.yml."""

import os
import sys

import pytest
from mobile_context import device, run, sees, step, tap

BUILD = os.environ.get("OMNIQA_SAMPLE_IOS", "")
pytestmark = [pytest.mark.skipif(sys.platform != "darwin" or not BUILD, reason="needs the simulator of CI"),
              pytest.mark.timeout(1200)]


def test_types_taps_and_comes_back(tmp_path):
    result, uploads = run(
        "ios", BUILD, tmp_path, step("Type a name", "fill", target={"label": "Your name"}, value="Zoe"),
        tap("Greet", sees("Hello Zoe")), device("background", {"kind": "app_running"}), device("foreground", sees("Hello Zoe")),
        device("rotate_landscape", {"kind": "app_running"}), device("rotate_portrait"), tap("Settings", sees("Dark mode")))
    assert result.status == "passed", result.summary
    assert any(u["type"] == "screenshot" and u["data"].startswith(b"\x89PNG") for u in uploads)


def test_a_crash_is_found_and_no_network_step_passes(tmp_path):
    result, _ = run("ios", BUILD, tmp_path, tap("Crash"))
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    result, _ = run("ios", BUILD, tmp_path, device("network_off", {"kind": "app_running"}))
    assert result.status == "blocked"
