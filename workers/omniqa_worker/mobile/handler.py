"""mobile.execute_scenario: runs a ScenarioSpec against a native Android or iOS app.

The same rules as on the desktop: what a phone cannot do is `blocked`, a check that cannot be made has passed=None, and
neither counts as a pass. An app that crashes or stops responding fails the scenario whatever the assertions say.
"""

import json
import re
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.builds import BadBuild, read_build
from omniqa_contracts.enums import EvidenceType, ExecutionResultStatus, Severity
from omniqa_contracts.protocol import AssertionResult, ScenarioResult, StepResult
from omniqa_contracts.scenario import Assertion, Step, Target

from ..common import compare
from ..desktop import handler as desktop
from ..desktop.driver import DriverError
from ..desktop.handler import _FATAL, _conclude, text_of, usable
from ..errors import PolicyBlocked
from .device import Device, open_device
from .screen import matches

FIND_SECONDS = 10.0
SETTLE_SECONDS = 3.0
# Android waits 5 seconds before it calls an app frozen.
CRASH_WATCH_SECONDS = {"android": 6.0, "ios": 3.0}
Status = ExecutionResultStatus
# These schemes reach files, other apps' internals or a script engine.
_BAD_SCHEMES = {"", "file", "content", "intent", "android-app", "javascript", "data", "blob", "about", "tel", "sms"}


class Session(desktop.Session):
    """The desktop's value handling, checks and uploads, with a phone underneath."""

    def __init__(self, ctx, device: Device):
        self.ctx, self.device, self.spec = ctx, device, ctx.input.scenario
        self.unique = secrets.token_hex(4)
        self.vars: dict[str, str] = {}
        self.account = next((a for a in ctx.accounts if a.role == self.spec.user_role), None)
        self.before: str | None = None
        self.typed_password = False

    # ---- looking
    def look(self) -> dict[str, Any]:
        return self.device.snapshot()

    def one(self, target: Target, need: str = "") -> dict[str, Any]:
        """The single control that matches, once it has stopped moving; or a point on the screen."""
        if not usable(target):
            raise DriverError("unsupported", "A CSS selector has no meaning in a mobile app.")
        target = self.target(target)
        until = time.monotonic() + FIND_SECONDS
        found, last = [], None
        while True:
            found = matches(self.look()["controls"], target)
            if len(found) == 1:
                if last == found[0]["bounds"] or time.monotonic() > until:
                    return found[0]
                last = found[0]["bounds"]
                continue
            last = None
            if time.monotonic() > until:
                break
            time.sleep(0.3)
        what = self.safe(target.description or target.name or target.label or target.text or target.test_id or "the control")
        if found:
            raise DriverError("ambiguous", f"{len(found)} controls match {what}.")
        if target.x is not None and target.y is not None and not need:
            return {"bounds": (round(target.x), round(target.y), 0, 0), "enabled": True}
        raise DriverError("not_found", f"No control matches {what}.")

    @staticmethod
    def centre(control: dict[str, Any]) -> tuple[float, float]:
        x, y, w, h = control["bounds"]
        return x + w / 2, y + h / 2

    def point(self, target: Target) -> tuple[float, float]:
        control = self.one(target)
        if "id" not in control and not self.look()["controls"]:
            raise DriverError("not_allowed", "Another app is on the screen, so a tap at a fixed point is not allowed.")
        return self.centre(control)

    def fingerprint(self) -> str:
        """Without the focus and what depends on the order of the controls."""
        kept = [[c[k] for k in ("role", "name", "value", "test_id", "enabled", "checked", "bounds")]
                for c in self.look()["controls"]]
        return json.dumps(kept)

    # ---- acting
    def do(self, step: Step) -> None:
        action, device = step.do, self.device
        self.before = None
        if any(a.kind == "state_changed" for a in step.assertions) and action.action not in ("launch_app", "wait_for"):
            self.before = self.settled()
        match action.action:
            case "launch_app":
                device.launch(self.value(action.app))
            case "click":
                if action.button == "right":
                    raise DriverError("unsupported", "A touch screen has no right button.")
                device.tap(*self.point(action.target), count=2 if action.double else action.count)
            case "fill":
                self.fill(action)
            case "select":
                device.tap(*self.point(action.target))
                device.tap(*self.point(Target(text=self.value(action.value))))
            case "set_checked":
                control = self.one(action.target, need="state")
                if control["checked"] is None:
                    raise DriverError("unsupported", "This control does not say whether it is on.")
                if control["checked"] != action.checked:
                    device.tap(*self.centre(control))
            case "drag":
                device.drag(self.point(action.target), self.point(action.to), hold_ms=700, ms=800)
            case "swipe":
                device.swipe(action.direction, self.one(action.target, need="size")["bounds"] if action.target else None)
            case "press":
                if action.target:
                    device.tap(*self.point(action.target))
                device.press(action.key)
            case "go_back":
                device.back()
            case "device":
                self.control(action.do, action.value)
            case "open_link":
                device.open_link(self.link(self.value(action.url)))
            case "wait_for":
                if action.milliseconds:
                    self.sleep(action.milliseconds / 1000)
                if action.target:
                    self.one(action.target)
            case "extract":
                self.extract(action)
            case other:
                raise DriverError("unsupported", f"{other} has no meaning in a mobile app.")

    def control(self, what: str, value: str) -> None:
        d = self.device
        match what:
            case "rotate_landscape" | "rotate_portrait":
                d.rotate(what.removeprefix("rotate_").upper())
            case "network_off" | "network_on":
                d.network(what == "network_on")
            case "grant_permission" | "deny_permission":
                d.permission(self.value(value), what == "grant_permission")
            case "background":
                d.background()
            case "foreground":
                d.foreground()
            case "terminate":
                d.terminate()

    def fill(self, action) -> None:
        control = self.one(action.target, need="field")
        secret = "account.password" in re.sub(r"\s", "", action.value)
        if control["role"] not in ("textbox", "searchbox"):
            raise DriverError("unsupported", "This control is not a text field.")
        if secret and not control["secure"]:
            raise DriverError("unsupported", "The password was not typed, because this field would show it.")
        self.typed_password |= control["secure"]
        self.device.fill(control, self.value(action.value), secret=control["secure"])

    def link(self, url: str) -> str:
        parts = urlsplit(url)
        if parts.scheme.lower() in _BAD_SCHEMES:
            raise DriverError("not_allowed", f"Links of the type {parts.scheme or '(none)'} are not allowed.")
        if parts.scheme.lower() in ("http", "https"):
            hosts = self.ctx.policy.network.allowed_hosts
            if parts.hostname not in {h.rsplit(":", 1)[0] for h in hosts} and parts.netloc not in hosts:
                raise DriverError("not_allowed", f"{parts.hostname} is not on the environment's list of allowed hosts.")
        return url

    def sleep(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            self.ctx.check_cancelled()
            time.sleep(min(0.5, left))

    def settled(self) -> str:
        """The state of the screen once two looks in a row agree."""
        until = time.monotonic() + SETTLE_SECONDS
        last = self.fingerprint()
        while time.monotonic() < until:
            time.sleep(0.2)
            now = self.fingerprint()
            if now == last:
                break
            last = now
        return last

    def extract(self, action) -> None:
        if action.source != "text":
            raise DriverError("unsupported", f"Extracting from {action.source} has no meaning in a mobile app.")
        # role=name as on the desktop, or test_id=ID.
        kind, _, name = (x.strip() for x in action.expression.partition("="))
        if not kind:
            raise DriverError("unsupported", "Say what to read, for example text=Total or test_id=total.")
        target = Target(test_id=name) if kind == "test_id" else Target(role=kind, name=name or None)
        control = self.one(target, need="text")
        if control["secure"]:
            raise DriverError("unsupported", "A password field cannot be read.")
        self.vars[action.var] = control["value"] or control["name"]

    # ---- checking
    def evaluate(self, a: Assertion) -> tuple[bool | None, str, str]:
        if a.kind == "app_running":
            passed, actual = self.device.running()
            return passed, "the app keeps running", actual
        if a.kind == "state_changed":
            if self.before is None:
                return None, "the app reacts", "the state before the step is unknown"
            changed = self.fingerprint() != self.before
            return changed, "the app reacts", "something changed" if changed else "nothing changed"
        if a.kind in ("text_visible", "text_absent"):
            if a.value in (None, ""):
                return None, "", "the check has no text"
            wanted = self.value(str(a.value))
            snapshot = self.look()
            seen = any(wanted.casefold() in text_of(c).casefold() for c in snapshot["controls"])
            actual = "visible" if seen else "not visible"
            if a.kind == "text_visible":
                return (True if seen else self.absent(snapshot)), f"text: {wanted}", actual
            return (False if seen else self._gone(snapshot)), f"no text: {wanted}", actual
        if a.kind in ("element_visible", "element_absent", "element_enabled", "element_count"):
            if not a.target or not usable(a.target):
                return None, "", "a CSS selector has no meaning in a mobile app"
            snapshot = self.look()
            found = matches(snapshot["controls"], self.target(a.target))
            actual = f"{len(found)} matching"
            if a.kind == "element_visible":
                return (True if found else self.absent(snapshot)), "visible", actual
            if a.kind == "element_absent":
                return (False if found else self._gone(snapshot)), "absent", actual
            if a.kind == "element_enabled":
                return (all(c["enabled"] for c in found) if found else None), "enabled", actual if not found else ", ".join(
                    "enabled" if c["enabled"] else "disabled" for c in found)
            if snapshot["truncated"] or a.number is None or a.op in ("contains", "exists"):
                return None, "", "the number of controls cannot be compared"
            return compare(a.op, len(found), a.number), f"{a.op} {a.number:g}", str(len(found))
        return None, "", f"{a.kind} cannot be checked in a mobile app"

    def _gone(self, snapshot: dict[str, Any]) -> bool | None:
        """An empty screen is another app or a crash. It does not prove that something is absent."""
        return self.absent(snapshot, True) if snapshot["controls"] else None

    # ---- evidence
    def password_visible(self) -> bool:
        words = [a.password for a in self.ctx.accounts if a.password]
        return any(w in text_of(c) for c in self.look()["controls"] for w in words)

    def screenshot(self, label: str, index: int) -> str | None:
        """A 'show password' button can put a password on the screen, so the picture is taken between two looks."""
        try:
            if self.typed_password and self.password_visible():
                raise DriverError("permission", "a password was visible")
            png = self.device.screenshot()
            if self.typed_password and self.password_visible():
                raise DriverError("permission", "a password was visible")
        except DriverError as e:
            self.ctx.event("log", f"No screenshot: {self.safe(str(e))}", code=e.code)
            return None
        self.ctx.live.show(png, 0, 0, mime_type="image/png")
        return self.upload(EvidenceType.SCREENSHOT, "image/png", self.safe(label), png, step_index=index)


def policy_problem(ctx, app_id: str) -> str | None:
    if app_id not in ctx.policy.allowed_apps:
        return f"{app_id} is not on this environment's list of allowed apps."
    spec = getattr(ctx.input, "scenario", None)
    if spec is None:
        return None
    if spec.adapter != ctx.input.platform:
        return f"This scenario is for {spec.adapter}, but the app is for {ctx.input.platform}."
    if spec.mutates_state and ctx.policy.autonomy == "observe":
        return "This scenario changes data, and the project only allows observing."
    if spec.destructive and not ctx.policy.allow_destructive:
        return "This scenario is destructive, and the environment does not allow that."
    return None


def prepare_build(ctx):
    """(path, what the build says about itself), or (None, None) for an app that is on the device already.

    It is read again here, because installing is the moment at which the list of allowed apps matters."""
    if not ctx.input.build_evidence_id:
        return None, None
    data = ctx.download(ctx.input.build_evidence_id)
    try:
        info = read_build(data)
    except BadBuild as e:
        raise PolicyBlocked(str(e)) from None
    if (info.platform, info.app_id) != (ctx.input.platform, ctx.input.app_id):
        raise PolicyBlocked(f"The build is {info.app_id} for {info.platform}, not {ctx.input.app_id}. It was not installed.")
    path = ctx.workdir / ("app.apk" if info.platform == "android" else "app.zip")
    path.write_bytes(data)
    return path, info


CRASHED = Assertion(kind="app_running", description="The app does not crash or freeze", oracle="universal",
                    severity_if_failed=Severity.HIGH)


def _record_crash(s: Session, result: ScenarioResult, index: int, what: str) -> DriverError:
    """As a failed check of its own, because a finding needs one."""
    text = s.safe(what)
    result.assertions.append(AssertionResult(step_index=index, assertion=CRASHED, passed=False,
                                             expected="the app keeps running", actual=text.splitlines()[0][:500]))
    result.console_errors.append(text[:4000])
    s.device.expected = "stopped"
    return DriverError("app_crashed", text.splitlines()[0])


def _run_steps(s: Session, steps: list[Step], result: ScenarioResult) -> DriverError | None:
    """Returns the error that ended the scenario early."""
    for index, step in enumerate(steps):
        s.ctx.check_cancelled()
        s.ctx.event("step.planned", step.title, step_index=index, action=step.do.action)
        started = time.monotonic()
        outcome = StepResult(index=index, title=step.title, status=Status.PASSED)
        result.steps.append(outcome)
        error = None
        try:
            s.do(step)
            checks = [s.check(index, a) for a in step.assertions]
            result.assertions += checks
            if any(c.passed is False for c in checks):
                outcome.status = Status.FAILED
            elif any(c.passed is None for c in checks):
                outcome.status = Status.BLOCKED
        except DriverError as e:
            error = e
        # A crash explains a control that was not found, so it is looked for after an error too.
        if error is None or error.code not in ("helper_failed", "not_allowed"):
            try:
                if what := s.device.crash():
                    error = _record_crash(s, result, index, what)
            except DriverError as e:
                error = error or e
        if error:
            outcome.error = s.safe(str(error))
            outcome.status = Status.FAILED if error.code == "app_crashed" else Status.BLOCKED
        if error is None or error.code not in ("helper_failed", "permission"):
            outcome.screenshot_evidence_id = s.screenshot(step.title, index)
        outcome.duration_ms = round((time.monotonic() - started) * 1000, 1)
        s.ctx.event("step.observed", outcome.error or step.title, step_index=index, status=outcome.status)
        if error:
            if step.optional and error.code not in _FATAL:
                outcome.status = Status.SKIPPED
                continue
            for later, rest in enumerate(steps[index + 1:], index + 1):
                result.steps.append(StepResult(index=later, title=rest.title, status=Status.SKIPPED))
            return error
    return None


def _late_crash(s: Session, result: ScenarioResult) -> DriverError | None:
    """An app needs a moment to die. The next step notices that; after the last step only this does."""
    until = time.monotonic() + CRASH_WATCH_SECONDS[s.device.platform]
    while not (what := s.device.crash()):
        if time.monotonic() >= until:
            return None
        s.sleep(0.5)
    ran = [x for x in result.steps if x.status != Status.SKIPPED]
    error = _record_crash(s, result, ran[-1].index if ran else 0, what)
    if ran:
        ran[-1].status, ran[-1].error = Status.FAILED, str(error)
    return error


def _start_video(s: Session) -> float | None:
    if not s.ctx.input.record_video:
        return None
    if any("account.password" in getattr(x.do, "value", "") for x in [*s.spec.steps, *s.spec.cleanup]):
        s.ctx.event("log", "No video: this scenario types a password.")
        return None
    try:
        s.device.start_video()
        return time.monotonic()
    except DriverError as e:
        s.ctx.event("log", f"No video: {e}", code=e.code)
        return None


def _stop_video(s: Session, started: float | None) -> None:
    if started is None:
        return
    try:
        video = s.device.stop_video()
    except DriverError as e:
        s.ctx.event("log", f"No video: {e}", code=e.code)
        return
    if video:
        s.upload(EvidenceType.VIDEO, "video/mp4", "Screen recording", video)
        s.ctx.usage["video_seconds"] = s.ctx.usage.get("video_seconds", 0) + min(time.monotonic() - started, 180)


def finish(ctx, device: Device | None, server) -> None:
    if device:
        for problem in device.close():
            ctx.event("log", f"The device was not fully reset. {problem}")
    if server:
        server.stop()


def execute_scenario(ctx, opener=open_device) -> dict:
    spec, given = ctx.input.scenario, ctx.input
    result = ScenarioResult(status=Status.BLOCKED, environment={"adapter": given.platform, "app": given.app_id})
    if problem := policy_problem(ctx, given.app_id):
        result.failure_classification, result.summary = desktop.Failure.POLICY_BLOCKED, problem
        return result.model_dump(mode="json")

    path, info = prepare_build(ctx)
    if info:
        result.environment["app_version"] = " ".join(x for x in (info.version_name, info.version_code) if x)
    started = time.monotonic()
    device = server = None
    try:
        device, server = opener(ctx, given.platform, given.app_id, given.device, tick=ctx.check_cancelled,
                                executable=info.executable if info else "")
        result.environment |= device.facts
        if path:
            device.install(path)
        session = Session(ctx, device)
        filming = _start_video(session)
        try:
            error = _run_steps(session, spec.steps, result)
            if error is None or error.code not in _FATAL:
                error = _late_crash(session, result) or error
            _conclude(result, error)
            if spec.cleanup and (error is None or error.code not in _FATAL):
                result.cleanup_ok = _run_steps(session, spec.cleanup, ScenarioResult(status=Status.PASSED)) is None
        finally:
            device.driver.without_tick()  # a cancelled job still keeps the evidence it has
            _stop_video(session, filming)
            if text := device.app_log():
                session.upload(EvidenceType.DEVICE_LOG, "text/plain", "Device log of the app", session.safe(text))
    except DriverError as e:
        _conclude(result, e)
    finally:
        finish(ctx, device, server)
        ctx.usage["mobile_seconds"] = ctx.usage.get("mobile_seconds", 0) + time.monotonic() - started
    return result.model_dump(mode="json")
