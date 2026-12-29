import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fake_appium import APP, Phone
from mobile_builds import apk, ios_app, zipped
from omniqa_contracts.builds import BadBuild, read_build
from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.protocol import (
    Account,
    JobPolicy,
    MobileDiscoverInput,
    MobileScenarioInput,
    ScenarioResult,
)
from omniqa_worker.desktop import handler as desktop
from omniqa_worker.desktop.driver import DriverError
from omniqa_worker.errors import PolicyBlocked
from omniqa_worker.mobile import device as devices
from omniqa_worker.mobile import explore, handler
from omniqa_worker.mobile.appium import AppiumServer, WebDriver
from omniqa_worker.mobile.device import Device, pick_simulator
from omniqa_worker.mobile.screen import read_android, read_ios

SECRET = "s3cret-pw"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(desktop, "ASSERT_SECONDS", 0.05)
    monkeypatch.setattr(handler, "FIND_SECONDS", 0.05)
    monkeypatch.setattr(handler, "CRASH_WATCH_SECONDS", {"android": 0.05, "ios": 0.05})
    monkeypatch.setattr(devices, "LAUNCH_SECONDS", 0.1)
    monkeypatch.setattr(explore, "SETTLE_SECONDS", 0.05)
    real = time.sleep
    monkeypatch.setattr(time, "sleep", lambda s: real(min(s, 0.01)))


class Context:
    def __init__(self, tmp_path, steps=None, *, policy=None, cancel_when=None, build=None, phone=None, video=False, **spec):
        self.phone, self.workdir, self.build = phone or Phone(), tmp_path, build
        common = {"platform": "android", "app_id": APP, "build_evidence_id": "ev_build" if build else None}
        if not build:
            self.phone.installed.add(APP)
        self.input = MobileDiscoverInput(**common) if steps is None else MobileScenarioInput(
            base_url="", scenario_execution_id="exec_1", record_video=video, **common, scenario={
                "key": "k", "title": "t", "category": "functional", "adapter": "android", "steps": steps, **spec})
        self.policy = JobPolicy(network={"allowed_hosts": ["shop.example.com"]}, **({"allowed_apps": [APP]} | (policy or {})))
        self.accounts = [Account(role="clerk", username="ann", password=SECRET)]
        self.usage, self.uploads, self.events, self.cancel_when = {}, [], [], cancel_when
        self.live = SimpleNamespace(show=lambda *a, **k: None)

    def event(self, type, message, **data):
        self.events.append((type, message, data))

    def upload(self, **meta):
        self.uploads.append(meta)
        return f"ev_{len(self.uploads)}"

    def upload_json(self, type, value, label=""):
        return self.upload(type=type, data=value.model_dump_json(), label=label)

    def download(self, evidence_id):
        assert evidence_id == "ev_build"
        return self.build

    def remaining_seconds(self):
        return 1000

    def check_cancelled(self):
        if self.cancel_when and self.cancel_when(self.phone):
            raise InterruptedError("cancelled")

    def opener(self, ctx, platform, app_id, wanted, *, tick, executable=""):
        def answer(request):
            status, value = self.phone.handle(request.method, request.url.path, json.loads(request.content or "{}"))
            return httpx.Response(status, json={"value": value})

        driver = WebDriver("http://127.0.0.1", tick, httpx.MockTransport(answer))
        device = Device(driver, platform, app_id, self.policy.allowed_apps, executable)
        device.open({})
        return device, None

    def run(self):
        return ScenarioResult.model_validate(handler.execute_scenario(self, self.opener))

    def discover(self):
        return explore.discover(self, self.opener)

    def scripts(self):
        return [name for name, _ in self.phone.scripts]


def step(action, *assertions, **do):
    return {"title": action, "do": {"action": action, **do}, "assertions": list(assertions)}


def button(name):
    return {"role": "button", "name": name}


def device_step(do, *assertions, value=""):
    return step("device", *assertions, do=do, value=value)


LAUNCH = step("launch_app", {"kind": "app_running"}, app=APP)
FILL = step("fill", target={"label": "Your name"}, value="Ada")


# ---------------------------------------------------------------- scenarios
def test_a_scenario_passes_with_evidence_and_leaves_no_app(tmp_path):
    ctx = Context(tmp_path, [
        LAUNCH, FILL,
        step("click", {"kind": "text_visible", "value": "hello ada"}, {"kind": "state_changed"},
             {"kind": "element_enabled", "target": button("Greet")}, target={"test_id": f"{APP}:id/greet"}),
        step("extract", var="said", source="text", expression="test_id=greeting"),
        step("swipe", {"kind": "text_visible", "value": "{{vars.said}}"}, direction="up"),
        step("click", {"kind": "text_visible", "value": "Dark mode"}, target={"text": "Settings"}),
        step("go_back", {"kind": "element_count", "target": button("Twin"), "op": "eq", "number": 2}),
    ], build=apk(), video=True)
    result = ctx.run()
    assert result.status == "passed", result.summary
    assert {u["type"] for u in ctx.uploads} == {"screenshot", "device_log", "video"}
    assert result.environment["os"] == "Android 14" and result.environment["app_version"] == "1.2 7"
    assert ctx.usage["mobile_seconds"] > 0
    assert APP not in ctx.phone.installed and ctx.phone.calls[-1][0] == "DELETE"


@pytest.mark.parametrize(("name", "words"), [("Crash", "IllegalStateException"), ("Freeze", "stopped responding")])
def test_a_crash_or_freeze_fails_with_a_failed_check(tmp_path, name, words):
    result = Context(tmp_path, [LAUNCH, step("click", target=button(name)), step("press", key="Enter")]).run()
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    assert words in result.summary and result.steps[2].status == "skipped"
    failed = [a for a in result.assertions if a.passed is False]
    assert failed[0].assertion.kind == "app_running" and failed[0].assertion.oracle == "universal"


def test_a_crash_shortly_after_the_last_step_fails(tmp_path, monkeypatch):
    monkeypatch.setattr(handler, "CRASH_WATCH_SECONDS", {"android": 1.0})
    result = Context(tmp_path, [LAUNCH, step("click", target=button("Crash soon"))]).run()
    assert result.status == "failed" and "later" in result.summary and result.steps[1].status == "failed"


def test_a_crash_at_launch_fails(tmp_path):
    phone = Phone()
    phone.crash_on_launch = True
    assert Context(tmp_path, [step("launch_app", app=APP)], phone=phone).run().status == "failed"


def test_a_crash_from_before_the_test_is_not_blamed_on_the_app(tmp_path):
    assert Context(tmp_path, [LAUNCH]).run().status == "passed"  # the fake device starts with an old crash in its log


def test_lost_input_on_rotation_is_found_and_the_screen_is_turned_back(tmp_path):
    ctx = Context(tmp_path, [LAUNCH, FILL, device_step("rotate_landscape", {"kind": "text_visible", "value": "Ada"})])
    result = ctx.run()
    assert (result.status, result.failure_classification) == ("failed", "application_failure")
    assert ctx.phone.orientation == "PORTRAIT"


def test_background_offline_links_and_permissions(tmp_path):
    ctx = Context(tmp_path, [
        LAUNCH, FILL, device_step("background", {"kind": "app_running"}),
        device_step("foreground", {"kind": "text_visible", "value": "Ada"}),
        device_step("network_off", {"kind": "app_running"}),
        device_step("deny_permission", {"kind": "app_running"}, value="camera"),
        step("open_link", {"kind": "text_visible", "value": "Dark mode"}, url="omniqasample://settings"),
        device_step("terminate"),
    ])
    result = ctx.run()
    assert result.status == "passed", result.summary
    assert ctx.phone.network == {"wifi": True, "data": True}  # it was never switched on by a step
    permissions = next(a for n, a in ctx.phone.scripts if n == "changePermissions")
    assert permissions == {"permissions": ["android.permission.CAMERA"], "appPackage": APP, "action": "revoke"}


@pytest.mark.parametrize(("steps", "failure"), [
    ([step("navigate", url="/")], "test_defect"),
    ([step("http_request", method="GET", url="/")], "test_defect"),
    ([step("login", role="clerk")], "test_defect"),
    ([step("click", target={"css": "#save"})], "test_defect"),
    ([step("click", target=button("Twin"))], "test_defect"),
    ([step("click", target=button("Nowhere"))], "test_defect"),
    ([step("click", target={"text": "12:30"})], "test_defect"),  # the system's status bar
    ([step("press", key="Power")], "test_defect"),
    ([device_step("grant_permission", value="everything")], "test_defect"),
    ([device_step("network_off"), step("press", {"kind": "no_server_error"}, key="Enter")], "test_defect"),
    ([device_step("terminate", {"kind": "app_running"})], "test_defect"),
    ([step("extract", var="v", source="text", expression="textbox=PIN")], "test_defect"),
    ([step("open_link", url="file:///etc/hosts")], "policy_blocked"),
    ([step("open_link", url="https://evil.example.net/")], "policy_blocked"),
    ([step("launch_app", app="com.android.settings")], "policy_blocked"),
])
def test_what_is_not_possible_is_blocked_and_never_passed(tmp_path, steps, failure):
    result = Context(tmp_path, [LAUNCH, *steps]).run()
    assert (result.status, result.failure_classification) == ("blocked", failure)
    assert result.summary


def test_another_app_in_front_is_neither_read_nor_tapped(tmp_path):
    phone = Phone()
    ctx = Context(tmp_path, [LAUNCH, device_step("background"), step("click", target={"text": "Buy now", "x": 5, "y": 5})],
                  phone=phone)
    result = ctx.run()
    assert (result.status, result.failure_classification) == ("blocked", "policy_blocked")
    assert not [c for c in phone.calls if c[1].endswith("/actions")]


@pytest.mark.parametrize(("policy", "spec"), [
    ({"allowed_apps": []}, {}), ({"allowed_apps": ["com.other"]}, {}),
    ({"autonomy": "observe"}, {"mutates_state": True}), ({}, {"destructive": True}), ({}, {"adapter": "ios"}),
])
def test_policy_blocks_before_the_device_is_touched(tmp_path, policy, spec):
    ctx = Context(tmp_path, [LAUNCH], policy=policy, **spec)
    result = ctx.run()
    assert (result.status, result.failure_classification) == ("blocked", "policy_blocked")
    assert ctx.phone.calls == []


def test_a_build_of_another_app_is_never_installed(tmp_path):
    ctx = Context(tmp_path, [LAUNCH], build=apk("com.other.app"))
    with pytest.raises(PolicyBlocked, match="com.other.app"):
        ctx.run()
    assert ctx.phone.calls == []


def test_a_missing_app_is_an_environment_problem(tmp_path):
    ctx = Context(tmp_path, [LAUNCH])
    ctx.phone.installed.clear()
    assert ctx.run().failure_classification == "environment_failure"


# ---------------------------------------------------------------- passwords
def test_a_password_reaches_its_field_but_no_event_log_or_result(tmp_path):
    ctx = Context(tmp_path, [LAUNCH, step("fill", {"kind": "text_absent", "value": "{{account.password}}"},
                                          target={"label": "PIN"}, value="{{account.password}}")],
                  user_role="clerk", video=True)
    result = ctx.run()
    assert result.status == "passed", result.summary
    assert any(b.get("text") == SECRET for _, _, b in ctx.phone.calls)
    texts = [u["data"] for u in ctx.uploads if isinstance(u["data"], str)]
    assert texts and SECRET not in result.model_dump_json() + repr(ctx.events) + "".join(texts)
    assert "video" not in {u["type"] for u in ctx.uploads}


def test_no_picture_is_taken_while_a_password_is_visible(tmp_path):
    ctx = Context(tmp_path, [LAUNCH, step("fill", target={"label": "PIN"}, value="{{account.password}}"),
                             step("press", key="Enter")], user_role="clerk")
    ctx.cancel_when = lambda phone: setattr(phone, "show_pin", bool(phone.pin))
    ctx.run()
    assert len([u for u in ctx.uploads if u["type"] == "screenshot"]) == 1


def test_a_password_is_not_typed_into_a_field_that_shows_it(tmp_path):
    ctx = Context(tmp_path, [LAUNCH, step("fill", target={"label": "Your name"}, value="{{account.password}}")],
                  user_role="clerk")
    assert ctx.run().status == "blocked"
    assert not any(b.get("text") == SECRET for _, _, b in ctx.phone.calls)


def test_the_log_holds_only_lines_of_the_app(tmp_path):
    ctx = Context(tmp_path, [LAUNCH])
    ctx.run()
    log = next(u["data"] for u in ctx.uploads if u["type"] == "device_log")
    assert "started" in log and "Mail" not in log


def test_cancelling_still_resets_the_device(tmp_path):
    ctx = Context(tmp_path, [LAUNCH, device_step("network_off"), step("press", key="Enter")], build=apk(),
                  cancel_when=lambda p: not p.network["wifi"])
    with pytest.raises(InterruptedError):
        ctx.run()
    assert ctx.phone.network["wifi"] and APP not in ctx.phone.installed


# ---------------------------------------------------------------- the explorer
def test_the_explorer_maps_screens_and_reports_crashes(tmp_path):
    ctx = Context(tmp_path, build=apk())
    ctx.discover()
    bundle = DiscoveryBundle.model_validate_json(ctx.uploads[-1]["data"])
    routes = {p.route for p in bundle.pages}
    assert {"/", "/settings"} <= routes
    assert any(t.to_key.startswith("/settings#") for t in bundle.transitions)
    crash = next(o for o in bundle.observations if "'Crash'" in o.title)
    assert crash.kind == "app_crash" and "IllegalStateException" in crash.detail
    risky = next(c for c in bundle.pages[0].controls if c.name == "Delete account")
    assert risky.destructive_hint and not risky.explored
    assert bundle.coverage.actions_skipped_by_policy and bundle.coverage.stop_reason
    assert APP not in ctx.phone.installed


@pytest.mark.parametrize("policy", [{"autonomy": "observe"}, {"is_production": True}])
def test_the_explorer_taps_nothing_when_it_may_only_observe(tmp_path, policy):
    ctx = Context(tmp_path, policy=policy)
    ctx.discover()
    assert len(DiscoveryBundle.model_validate_json(ctx.uploads[-1]["data"]).pages) == 1
    assert not [c for c in ctx.phone.calls if c[1].endswith("/actions")]


def test_the_explorer_keeps_to_its_budget(tmp_path):
    ctx = Context(tmp_path, policy={"budget": {"max_actions": 2}})
    assert ctx.discover()["coverage"]["actions_taken"] <= 3


# ---------------------------------------------------------------- the server and the protocol
FAKE = [sys.executable, str(Path(__file__).with_name("fake_appium.py"))]


def test_the_server_listens_on_loopback_under_a_secret_path_and_stops(tmp_path):
    server = AppiumServer(tmp_path / "log", "uiautomator2", lambda: None, FAKE)
    assert re.fullmatch(r"http://127\.0\.0\.1:\d+/[0-9a-f]{24}", server.url)
    driver = WebDriver(server.url, lambda: None)
    driver.start({}, 5)
    assert driver.run("queryAppState", appId=APP) == 1
    with pytest.raises(DriverError) as e:
        driver.run("shell", command="id")
    assert e.value.code == "unsupported"
    driver.close()
    server.stop()
    with pytest.raises(httpx.TransportError):
        httpx.get(f"{server.url}/status", trust_env=False)


def test_a_server_that_does_not_start_is_reported(tmp_path):
    with pytest.raises(DriverError, match="no java") as e:
        AppiumServer(tmp_path / "log", "uiautomator2", lambda: None, [sys.executable, "-c", "import sys; sys.exit('no java')"])
    assert e.value.code == "helper_failed"


def test_a_hanging_device_does_not_delay_cancelling():
    def hang(request):
        while not stop:
            pass
        return httpx.Response(200, json={"value": None})

    stop: list = []

    def tick():
        if ticks:
            stop.append(1)
            raise InterruptedError
        ticks.append(1)

    ticks: list = []
    driver = WebDriver("http://127.0.0.1", tick, httpx.MockTransport(hang))
    driver.session = "s1"
    with pytest.raises(InterruptedError):
        driver.call("GET", "/source")


# ---------------------------------------------------------------- reading screens and builds
def test_a_source_with_entities_is_refused():
    with pytest.raises(DriverError):
        read_android('<!DOCTYPE a [<!ENTITY b "c">]><hierarchy/>', {APP})


IOS = """<AppiumAUT><XCUIElementTypeApplication type="x" name="Sample" label="Sample" enabled="true" visible="true" x="0" y="0" width="390" height="844">
<XCUIElementTypeButton name="save" label="Save" enabled="true" visible="true" x="10" y="20" width="100" height="40">
 <XCUIElementTypeStaticText name="Save" label="Save" value="Save" enabled="true" visible="true" x="12" y="22" width="90" height="30"/></XCUIElementTypeButton>
<XCUIElementTypeSecureTextField label="PIN" value="••••" enabled="true" visible="true" x="10" y="80" width="100" height="40"/>
<XCUIElementTypeSwitch label="Loud" value="1" enabled="false" visible="true" x="10" y="120" width="50" height="30"/>
<XCUIElementTypeStaticText label="Hidden" enabled="true" visible="false" x="0" y="0" width="1" height="1"/>
</XCUIElementTypeApplication></AppiumAUT>"""


def test_ios_screens():
    from omniqa_contracts.scenario import Target
    from omniqa_worker.mobile.screen import matches

    controls = read_ios(IOS, APP, {APP})["controls"]
    assert [(c["role"], c["name"], c["checked"]) for c in controls] == [
        ("button", "Save", None), ("text", "Save", None), ("textbox", "PIN", None), ("switch", "Loud", True)]
    assert controls[2]["secure"] and controls[2]["value"] == ""
    assert [c["role"] for c in matches(controls, Target(text="Save"))] == ["button"]
    assert read_ios(IOS, "com.apple.springboard", {APP})["controls"] == []


def test_choosing_a_simulator():
    def d(name, state="Shutdown"):
        return {"name": name, "udid": f"id-{name}", "state": state}

    listing = {"devices": {"com.apple.CoreSimulator.SimRuntime.iOS-17-2": [d("iPhone 15"), d("iPad Air")],
                           "com.apple.CoreSimulator.SimRuntime.iOS-18-0": [d("iPhone 16")],
                           "com.apple.CoreSimulator.SimRuntime.watchOS-11-0": [d("Watch")]}}
    assert pick_simulator(listing, None)["appium:deviceName"] == "iPhone 16"
    assert pick_simulator(listing, "iPad Air")["appium:platformVersion"] == "17.2"
    with pytest.raises(DriverError):
        pick_simulator(listing, "Watch")


@pytest.mark.parametrize("utf8", [False, True])
def test_reading_an_apk(utf8):
    info = read_build(apk(utf8=utf8))
    assert (info.platform, info.app_id, info.version_name, info.version_code, info.min_os) == (
        "android", APP, "1.2", "7", "24")
    assert info.permissions == ["android.permission.CAMERA"]


def test_reading_an_ios_app():
    info = read_build(ios_app())
    assert (info.platform, info.app_id, info.version_name, info.executable) == ("ios", APP, "2.0", "Sample")


@pytest.mark.parametrize(("data", "words"), [
    (b"MZ not a zip", "not an app build"), (zipped({"a.txt": "x"}), "not an app build"),
    (zipped({"Payload/A.app/Info.plist": b""}), "real iPhones"), (zipped({"BundleConfig.pb": b""}), "App Bundle"),
    (ios_app(platform="iPhoneOS"), "simulator"), (zipped({"AndroidManifest.xml": b"<manifest/>"}), "cannot be read"),
    (zipped({"../x": b"", "AndroidManifest.xml": b""}), "outside"), (apk("no-dots"), "package or bundle id"),
    (apk(split="config.en"), "universal"), (apk()[:-40], "damaged"),
])
def test_what_is_not_a_usable_build(data, words):
    with pytest.raises(BadBuild, match=words):
        read_build(data)
