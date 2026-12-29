"""The real worker, Appium and the sample app on an emulator. Started by .github/workflows/mobile.yml.

OMNIQA_SAMPLE_APK is the path of the built sample. Without it nothing here runs.
"""

import os

import pytest
from mobile_context import APP, PASSWORD, device, discover, run, sees, step, tap
from omniqa_contracts.discovery import DiscoveryBundle

APK = os.environ.get("OMNIQA_SAMPLE_APK", "")
pytestmark = [pytest.mark.skipif(not APK, reason="needs the emulator of CI"), pytest.mark.timeout(900)]
NAME = step("Type a name", "fill", target={"label": "Your name"}, value="Zoë")


def test_types_taps_and_reads_the_answer(tmp_path):
    result, uploads = run(
        "android", APK, tmp_path, NAME,
        tap("Greet", sees("Hello Zoë"), {"kind": "state_changed"}),
        tap("Settings", sees("Dark mode")),
        step("Dark", "set_checked", {"kind": "app_running"}, target={"role": "switch", "name": "Dark mode"}, checked=True),
        step("Back", "go_back", {"kind": "element_visible", "target": {"test_id": "greet"}}), video=True)
    assert result.status == "passed", result.summary
    shots = [u for u in uploads if u["type"] == "screenshot"]
    assert len(shots) == 6 and all(u["data"].startswith(b"\x89PNG") for u in shots)
    assert any(u["type"] == "video" and b"ftyp" in u["data"][:32] for u in uploads)
    assert any(u["type"] == "device_log" and APP in u["data"] for u in uploads)


def test_a_crash_after_the_last_step_is_found(tmp_path):
    result, _ = run("android", APK, tmp_path, tap("Crash"))
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    assert "IllegalStateException" in result.summary


def test_a_dead_button_and_lost_input_are_found(tmp_path):
    result, _ = run("android", APK, tmp_path, tap("Help", {"kind": "state_changed"}))
    assert result.status == "failed" and "nothing changed" in result.summary
    result, _ = run("android", APK, tmp_path, NAME, device("rotate_landscape", sees("Zoë")))
    assert result.status == "failed"


def test_life_cycle_network_links_and_permissions(tmp_path):
    result, _ = run(
        "android", APK, tmp_path, NAME, device("background", {"kind": "app_running"}), device("foreground", sees("Zoë")),
        device("network_off", {"kind": "app_running"}), device("network_on"),
        device("grant_permission", value="camera"), device("deny_permission", {"kind": "app_running"}, value="camera"),
        step("Open the settings", "open_link", sees("Dark mode"), url="omniqasample://settings"),
        device("terminate"), step("Start again", "launch_app", {"kind": "app_running"}, app=APP))
    assert result.status == "passed", result.summary


def test_a_password_stays_out_of_all_evidence(tmp_path):
    result, uploads = run(
        "android", APK, tmp_path, step("Type the PIN", "fill", {"kind": "text_absent", "value": "{{account.password}}"},
                                       target={"test_id": "pin"}, value="{{account.password}}"), user_role="clerk")
    assert result.status == "passed", result.summary
    assert PASSWORD not in result.model_dump_json() + "".join(u["data"] for u in uploads if isinstance(u["data"], str))


def test_the_explorer_finds_the_second_screen_and_the_crash(tmp_path):
    bundle = DiscoveryBundle.model_validate_json(discover("android", APK, tmp_path))
    print(bundle.model_dump_json(indent=1))
    assert "/settings" in {p.route for p in bundle.pages} and bundle.transitions
    assert any(o.kind == "app_crash" and "'Crash'" in o.title for o in bundle.observations)
