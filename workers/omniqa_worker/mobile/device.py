"""One device or simulator with one app under test. Everything it changes is undone in `close`."""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..desktop.driver import DriverError
from .appium import AppiumServer, WebDriver, environment
from .screen import SPRINGBOARD, read_android, read_ios

LAUNCH_SECONDS = 25.0
POLL = 0.4
VIDEO_SECONDS = 180  # one recording of Android's screenrecord; longer ones would need ffmpeg to join the parts
REPORT_SECONDS = 4.0
MAX_LOG_LINES = 20_000
_ELEMENT = "element-6066-11e4-a52e-4f735466cecf"
_KEYS = {"enter": 66, "back": 4, "tab": 61, "backspace": 67, "delete": 112, "escape": 111, "space": 62, "arrowup": 19,
         "arrowdown": 20, "arrowleft": 21, "arrowright": 22, "volumeup": 24, "volumedown": 25, "search": 84, "menu": 82}
_IOS_KEYS = {"enter": "\n", "tab": "\t", "backspace": "\b", "space": " "}
_IOS_BUTTONS = {"volumeup": "volumeUp", "volumedown": "volumeDown"}
_ANDROID_PERMISSIONS = {
    "camera": ["CAMERA"], "microphone": ["RECORD_AUDIO"], "location": ["ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION"],
    "contacts": ["READ_CONTACTS"], "calendar": ["READ_CALENDAR"], "photos": ["READ_MEDIA_IMAGES"],
    "notifications": ["POST_NOTIFICATIONS"], "phone": ["READ_PHONE_STATE"], "sms": ["READ_SMS"],
    "storage": ["READ_EXTERNAL_STORAGE"],
}
_IOS_PERMISSIONS = {"camera", "microphone", "location", "contacts", "calendar", "photos", "notifications", "reminders",
                    "motion", "health", "homekit", "medialibrary", "siri", "speech", "faceid", "usertracking"}


def _output(argv: list[str], missing: str) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=environment())  # noqa: S603 - fixed argv
    except (OSError, subprocess.TimeoutExpired):
        raise DriverError("no_window", missing) from None
    if done.returncode:
        raise DriverError("no_window", missing)
    return done.stdout


def choose_android(wanted: str | None) -> dict[str, Any]:
    """Capabilities that name the device: a serial number, or an emulator that Appium then starts."""
    home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT") or ""
    adb = shutil.which("adb", path=os.path.join(home, "platform-tools")) or shutil.which("adb")
    if not adb:
        raise DriverError("permission", "The Android SDK platform tools were not found. Set ANDROID_HOME.")
    lines = _output([adb, "devices"], "The list of Android devices could not be read.").splitlines()[1:]
    ready = [x.split()[0] for x in lines if x.split()[1:2] == ["device"]]
    if wanted in ready or (wanted is None and ready):
        return {"appium:udid": wanted or ready[0]}
    emulator = shutil.which("emulator", path=os.path.join(home, "emulator")) or shutil.which("emulator")
    if emulator:
        names = _output([emulator, "-list-avds"], "The list of Android emulators could not be read.").split()
        if wanted in names or (wanted is None and names):
            return {"appium:avd": wanted or names[0], "appium:avdLaunchTimeout": 180_000, "appium:avdReadyTimeout": 180_000}
    raise DriverError("no_window", f"The Android device {wanted} is not connected." if wanted
                      else "No Android device is connected, and there is no emulator to start.")


def choose_ios(wanted: str | None) -> dict[str, Any]:
    if sys.platform != "darwin":
        raise DriverError("permission", "iOS tests need a Mac with Xcode.")
    text = _output(["/usr/bin/xcrun", "simctl", "list", "devices", "available", "-j"],
                   "The iOS simulators could not be listed. Install Xcode and a simulator.")
    return pick_simulator(json.loads(text), wanted)


def pick_simulator(listing: dict[str, Any], wanted: str | None) -> dict[str, Any]:
    """By id or name. Without a wish: one that already runs, else the first iPhone of the newest iOS."""
    found = []
    for runtime, devices in listing.get("devices", {}).items():
        if version := re.search(r"\.iOS-(\d+)-(\d+)", runtime):
            found += [(d["state"] == "Booted", (int(version[1]), int(version[2])), d) for d in devices]
    if wanted:
        found = [f for f in found if wanted in (f[2]["udid"], f[2]["name"])]
    else:
        found = [f for f in found if f[0] or f[2]["name"].startswith("iPhone")]
    if not found:
        raise DriverError("no_window", f"There is no iOS simulator {wanted}." if wanted else "There is no iOS simulator.")
    _, version, device = max(found, key=lambda f: f[:2])
    return {"appium:udid": device["udid"], "appium:deviceName": device["name"],
            "appium:platformVersion": f"{version[0]}.{version[1]}"}


class Device:
    def __init__(self, driver: WebDriver, platform: str, app_id: str, allowed: list[str], executable: str = ""):
        self.driver, self.platform, self.app_id = driver, platform, app_id
        self.allowed, self.executable = set(allowed), executable
        self.app = app_id  # the app that is being used now
        self.expected = "stopped"  # front | back | stopped
        self.log: list[str] = []
        self.facts: dict[str, str] = {}
        self._pids: set[str] = set()
        self._scanned = 0  # lines looked at already
        self._floor = 0  # lines before this one belong to a crash that was reported
        self._report: str | None = None
        self._launched: set[str] = set()
        self._undo: dict[str, Callable[[], Any]] = {}
        self._wireless = False

    @property
    def android(self) -> bool:
        return self.platform == "android"

    # ---- the session
    def open(self, capabilities: dict[str, Any]) -> None:
        common = {"appium:noReset": True, "appium:newCommandTimeout": 300}
        if self.android:
            capabilities = {
                "platformName": "Android", "appium:automationName": "UiAutomator2", "appium:clearDeviceLogsOnStart": True,
                "appium:disableWindowAnimation": True, "appium:adbExecTimeout": 60_000,
                "appium:uiautomator2ServerLaunchTimeout": 90_000, **common, **capabilities}
        else:
            capabilities = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:wdaLaunchTimeout": 300_000,
                            **common, **capabilities}
        try:
            self.driver.start(capabilities, timeout=420 if self.android else 700)
        except DriverError as e:
            raise DriverError("no_window", f"The device could not be prepared. {e}") from None
        got = self.driver.capabilities
        self._wireless = ":" in str(capabilities.get("appium:udid", ""))
        self.facts = {"os": f"{'Android' if self.android else 'iOS'} {got.get('platformVersion', '')}".strip(),
                      "device": str(got.get("deviceModel") or got.get("deviceName") or "")}
        self._read_logs()
        self.log.clear()  # what happened before is not about this app
        self._scanned = 0

    def install(self, build: Path) -> None:
        self.remove()
        self._undo["app"] = self.remove
        try:
            if self.android:
                self.driver.run("installApp", 240, appPath=str(build), allowTestPackages=True, timeout=180_000)
            else:
                self.driver.run("installApp", 240, app=str(build), timeoutMs=180_000)
        except DriverError as e:
            raise DriverError("not_installed", f"The build could not be installed. {e}") from None

    def remove(self) -> None:
        if self.driver.run("isAppInstalled", **self._id()):
            self.driver.run("removeApp", 90, **self._id())

    def _id(self, app: str | None = None) -> dict[str, str]:
        return {"appId" if self.android else "bundleId": app or self.app_id}

    # ---- life of the app
    def launch(self, app: str) -> None:
        if app not in self.allowed:
            raise DriverError("not_allowed", f"{app} is not on the list of allowed apps.")
        if not self.driver.run("isAppInstalled", **self._id(app)):
            raise DriverError("not_installed", f"{app} is not installed on the device.")
        self._launched.add(app)
        self.app = app
        self._bring_to_front()

    def _bring_to_front(self) -> None:
        self.driver.run("activateApp", 60, **self._id(self.app))
        self.expected = "front"
        until = time.monotonic() + LAUNCH_SECONDS
        while True:
            state = self.state()
            if state >= 3 and self.snapshot()["controls"]:
                return
            if self.crash(ended=False):  # the caller looks again and reports it
                return
            if time.monotonic() > until:
                raise DriverError("no_window", f"{self.app} did not show a screen in {LAUNCH_SECONDS:g} seconds.")
            time.sleep(POLL)

    def state(self) -> int:
        """0 not installed, 1 not running, 2 suspended, 3 in the background, 4 on the screen."""
        return int(self.driver.run("queryAppState", **self._id(self.app)) or 0)

    def running(self) -> tuple[bool | None, str]:
        if self.expected == "stopped":
            return None, "the test itself stopped the app, or did not start it"
        state = self.state()
        if state <= 1:
            return (False, "the app is not running") if self.expected == "front" else (
                None, "the system ended the app while it was in the background")
        if self.expected == "front" and state < 4 and not self.snapshot()["controls"]:
            return False, "the app left the screen"
        return True, "the app is running"

    def terminate(self) -> None:
        self.driver.run("terminateApp", **self._id(self.app))
        self.expected = "stopped"

    def background(self) -> None:
        self.driver.run("backgroundApp", seconds=-1)
        self.expected = "back"

    def foreground(self) -> None:
        if self.expected == "stopped":
            raise DriverError("unsupported", "The app is not running, so it cannot come back to the foreground.")
        self._bring_to_front()

    def back(self) -> None:
        self.driver.call("POST", "/back")
        if self.expected == "front" and 1 < self.state() < 4 and not self.snapshot()["controls"]:
            self.expected = "back"  # Back on the first screen leaves an app. That is normal

    def open_link(self, url: str) -> None:
        self.driver.run("deepLink", 60, url=url, **({"package": self.app_id} if self.android else {"bundleId": self.app_id}))
        self.app, self.expected = self.app_id, "front"
        self._launched.add(self.app_id)
        time.sleep(POLL)

    # ---- the screen
    def snapshot(self) -> dict[str, Any]:
        front = "" if self.android else str((self.driver.run("activeAppInfo") or {}).get("bundleId", ""))
        if front and front not in self.allowed | {SPRINGBOARD}:
            return {"controls": [], "truncated": False}
        source = self.driver.call("GET", "/source")
        return read_android(source, self.allowed) if self.android else read_ios(source, front, self.allowed)

    def screenshot(self) -> bytes:
        return base64.b64decode(self.driver.call("GET", "/screenshot"))

    def place(self) -> str:
        """The Android activity, which helps to tell screens apart. iOS has nothing like it."""
        return str(self.driver.run("getCurrentActivity") or "") if self.android else ""

    def tap(self, x: float, y: float, count: int = 1, gap_ms: int = 60) -> None:
        once = [{"type": "pointerDown", "button": 0}, {"type": "pause", "duration": 50}, {"type": "pointerUp", "button": 0}]
        self._touch([(x, y, 0)], once + (([{"type": "pause", "duration": gap_ms}] + once) * (count - 1)))

    def drag(self, start: tuple[float, float], end: tuple[float, float], hold_ms: int = 0, ms: int = 400) -> None:
        self._touch([(*start, 0)], [{"type": "pointerDown", "button": 0}, {"type": "pause", "duration": hold_ms},
                                    {"type": "pointerMove", "duration": ms, "x": round(end[0]), "y": round(end[1])},
                                    {"type": "pointerUp", "button": 0}])

    def _touch(self, moves: list[tuple[float, float, int]], rest: list[dict]) -> None:
        first = [{"type": "pointerMove", "duration": d, "x": round(x), "y": round(y)} for x, y, d in moves]
        self.driver.call("POST", "/actions", {"actions": [{
            "type": "pointer", "id": "finger", "parameters": {"pointerType": "touch"}, "actions": first + rest}]})

    def swipe(self, direction: str, bounds: tuple[int, int, int, int] | None) -> None:
        if bounds is None:
            r = self.driver.call("GET", "/window/rect")
            bounds = (0, 0, r["width"], r["height"])
        x, y, w, h = bounds
        # Away from the edges, where the system has gestures of its own.
        left, right, top, bottom = x + w * 0.2, x + w * 0.8, y + h * 0.25, y + h * 0.75
        middle_x, middle_y = x + w / 2, y + h / 2
        start, end = {"up": ((middle_x, bottom), (middle_x, top)), "down": ((middle_x, top), (middle_x, bottom)),
                      "left": ((right, middle_y), (left, middle_y)), "right": ((left, middle_y), (right, middle_y))}[direction]
        self.drag(start, end)

    def fill(self, control: dict, text: str, secret: bool) -> None:
        """Sets the value of exactly this field. Typing into whatever has the focus could show a password elsewhere."""
        found = self.driver.call("POST", "/elements", {"using": "xpath", "value": control["xpath"]})
        if len(found) != 1:
            raise DriverError("stale", "The field moved before it could be filled in.")
        element = f"/element/{found[0][_ELEMENT]}"
        self.driver.call("POST", f"{element}/clear")
        if text:
            self.driver.call("POST", f"{element}/value", {"text": text}, secret=secret)
        if self.android and self.driver.run("isKeyboardShown"):
            try:
                self.driver.run("hideKeyboard")
            except DriverError:
                pass  # some keyboards cannot be closed; the next step then finds what it can

    def press(self, key: str) -> None:
        name = key.lower().replace(" ", "")
        if name == "home":
            self.background()
        elif name == "back":
            self.back()
        elif self.android and name in _KEYS:
            self.driver.run("pressKey", keycode=_KEYS[name])
        elif not self.android and name in _IOS_BUTTONS:
            self.driver.run("pressButton", name=_IOS_BUTTONS[name])
        elif not self.android and name in _IOS_KEYS:
            active = self.driver.call("GET", "/element/active")
            self.driver.call("POST", f"/element/{active[_ELEMENT]}/value", {"text": _IOS_KEYS[name]})
        else:
            raise DriverError("unsupported", f"The key {key} does not exist on this device.")

    # ---- the device
    def rotate(self, orientation: str) -> None:
        self._undo.setdefault("rotation", lambda: self.driver.call("POST", "/orientation", {"orientation": "PORTRAIT"}))
        self.driver.call("POST", "/orientation", {"orientation": orientation})
        if self.driver.call("GET", "/orientation") != orientation:
            raise DriverError("unsupported", f"The screen did not turn to {orientation.lower()}.")
        time.sleep(POLL)

    def network(self, on: bool) -> None:
        if not self.android:
            raise DriverError("unsupported", "The iOS simulator uses the Mac's network, which cannot be switched off.")
        if self._wireless:
            raise DriverError("unsupported", "This device is connected over the network, so it has to stay online.")
        if "network" not in self._undo:
            before = self.driver.run("getConnectivity", services=["wifi", "data"])
            self._undo["network"] = lambda: self.driver.run("setConnectivity", wifi=before["wifi"], data=before["data"])
        self.driver.run("setConnectivity", wifi=on, data=on)
        until = time.monotonic() + 10
        while True:
            now = self.driver.run("getConnectivity", services=["wifi", "data"])
            if (any if on else all)(now[k] == on for k in ("wifi", "data")):
                return
            if time.monotonic() > until:
                raise DriverError("unsupported", f"The network could not be switched {'on' if on else 'off'} on this device.")
            time.sleep(POLL)

    def permission(self, name: str, grant: bool) -> None:
        key = name.strip().lower().replace(" ", "")
        before = self.expected
        try:
            if self.android:
                full = [f"android.permission.{p}" for p in _ANDROID_PERMISSIONS.get(key, [])] or [name.strip()]
                if not re.fullmatch(r"[A-Za-z][\w.]+", full[0]) or "." not in full[0]:
                    raise DriverError("unsupported", f"Unknown permission {name}. Use a name such as camera or location.")
                self.driver.run("changePermissions", permissions=full, appPackage=self.app_id,
                                action="grant" if grant else "revoke")
            else:
                if key not in _IOS_PERMISSIONS:
                    raise DriverError("unsupported", f"Unknown permission {name}. Use a name such as camera or location.")
                value = ("inuse" if grant else "never") if key == "location" else "yes" if grant else "no"
                self.driver.run("setPermission", bundleId=self.app_id, access={key: value})
        except DriverError as e:
            if e.code == "unsupported":
                raise
            raise DriverError("unsupported", f"The permission {name} could not be changed. {e}") from None
        # Both systems end a running app when a permission is taken away.
        if before == "front":
            time.sleep(1)
            if self.state() <= 1:
                self._bring_to_front()

    # ---- what the device says
    def _read_logs(self) -> None:
        for kind in ("logcat",) if self.android else ("syslog", "crashlog"):
            for entry in self.driver.call("POST", "/se/log", {"type": kind}) or []:
                self.log.append(str(entry.get("message", ""))[:4000])
        if (extra := len(self.log) - MAX_LOG_LINES) > 0:
            del self.log[:extra]
            self._scanned, self._floor = max(0, self._scanned - extra), max(0, self._floor - extra)

    def crash(self, ended: bool = True) -> str | None:
        """What went wrong, or None. `ended`: also notice an app that is gone without a report."""
        if report := self._report or self._reported():
            return report
        if not (ended and self.expected == "front" and self.state() <= 1):
            return None
        # The app is gone, but the device can still be writing down why.
        until = time.monotonic() + REPORT_SECONDS
        while time.monotonic() < until:
            time.sleep(0.5)
            if report := self._reported():
                return report
        return f"{self.app} closed without a crash report"

    def _reported(self) -> str | None:
        self._read_logs()
        # A few lines back, because a report can arrive in two parts.
        lines, self._scanned = self.log[max(self._floor, self._scanned - 60):], len(self.log)
        for app in sorted(self._launched):
            if report := (_android_crash if self.android else _ios_crash)(lines, app, self.executable):
                self._report = report
                return report
        return None

    def after_crash(self) -> None:
        """Go on after a crash that was reported. Only the explorer does this."""
        self._read_logs()
        self._report, self._floor, self.expected = None, len(self.log), "stopped"

    def app_log(self) -> str:
        """Only the lines of the app under test: a device's log also holds other apps' private data."""
        try:
            self._read_logs()
        except DriverError:
            pass  # what was read before is still useful
        if not self.android:
            names = [n for n in (self.executable, *self._launched) if n]
            return "\n".join(x for x in self.log if any(n in x for n in names))
        about = [re.compile(rf"(?<![\w.]){re.escape(a)}(?![\w.])") for a in self._launched]
        started = [re.compile(rf"(?:Start proc (\d+):{re.escape(a)}[/:]|Process: {re.escape(a)}(?::\w+)?, PID: (\d+))")
                   for a in self._launched]
        for line in self.log:
            for p in started:
                if m := p.search(line):
                    self._pids.add(m[1] or m[2])
        out = []
        for line in self.log:
            parts = line.split(None, 4)  # date, time, pid, tid, level and the rest
            if (len(parts) > 2 and parts[2] in self._pids) or any(p.search(line) for p in about):
                out.append(line)
        return "\n".join(out)

    def start_video(self) -> None:
        options = {"timeLimit": VIDEO_SECONDS, "forceRestart": True}
        if not self.android:
            options |= {"videoType": "libx264", "pixelFormat": "yuv420p"}
        self.driver.call("POST", "/appium/start_recording_screen", {"options": options})
        self._undo["video"] = self.stop_video

    def stop_video(self) -> bytes:
        self._undo.pop("video", None)
        return base64.b64decode(self.driver.call("POST", "/appium/stop_recording_screen", {}, timeout=120) or "")

    # ---- the end
    def close(self) -> list[str]:
        """Returns what could not be undone."""
        self.driver.without_tick()
        problems = []
        if self.driver.session:
            steps: list[tuple[str, Callable[[], Any]]] = [
                (k, self._undo[k]) for k in ("video", "network", "rotation") if k in self._undo]
            steps += [("stop the app", lambda a=a: self.driver.run("terminateApp", **self._id(a))) for a in self._launched]
            if "app" in self._undo:
                steps.append(("app", self._undo["app"]))
            for name, step in steps:
                try:
                    step()
                except DriverError as e:
                    problems.append(f"{name}: {e}")
        self.driver.close()
        return problems


def _android_crash(lines: list[str], app: str, _executable: str) -> str | None:
    name = rf"{re.escape(app)}(?::[\w.]+)?"
    fatal, native = re.compile(rf"Process: {name}, PID: "), re.compile(rf">>> {name} <<<")
    frozen = re.compile(rf"\bANR in {name}(?![\w.])")
    for i, line in enumerate(lines):
        if frozen.search(line):
            return f"{app} stopped responding (ANR)"
        if native.search(line):
            signal = next((m[1] for x in lines[i:i + 10] if (m := re.search(r"signal \d+ \((SIG\w+)\)", x))), "")
            return f"{app} crashed in native code {signal}".strip()
        if fatal.search(line):
            stack = [x.split("AndroidRuntime:", 1)[1].strip() for x in lines[i + 1:i + 40] if "AndroidRuntime:" in x]
            return "\n".join([f"{app} crashed: {stack[0] if stack else 'no stack trace'}", *stack[1:25]])
    return None


def _ios_crash(lines: list[str], app: str, executable: str) -> str | None:
    """`crashlog` entries hold a whole report each, in JSON or in the older text form."""
    ids = [re.compile(rf'"bundleID"\s*:\s*"{re.escape(app)}"'), re.compile(rf"^Identifier:\s+{re.escape(app)}\s*$", re.M)]
    for line in lines:
        if any(p.search(line) for p in ids):
            kind = re.search(r'"type"\s*:\s*"(EXC_\w+)"|Exception Type:\s+(\w+)', line)
            return f"{app} crashed: {(kind[1] or kind[2]) if kind else 'see the device log'}"
        if executable and re.search(rf"\b{re.escape(executable)}\b.*Terminating app due to uncaught exception", line):
            return f"{app} crashed: {line.split('Terminating app due to', 1)[1].strip()[:300]}"
    return None


def open_device(ctx, platform: str, app_id: str, wanted: str | None, *, tick: Callable[[], None],
                executable: str = "") -> tuple[Device, AppiumServer]:
    capabilities = choose_android(wanted) if platform == "android" else choose_ios(wanted)
    server = AppiumServer(ctx.workdir / "appium.log", "uiautomator2" if platform == "android" else "xcuitest", tick)
    device = Device(WebDriver(server.url, tick), platform, app_id, ctx.policy.allowed_apps, executable)
    try:
        device.open(capabilities)
    except BaseException:
        device.close()
        server.stop()
        raise
    return device, server
