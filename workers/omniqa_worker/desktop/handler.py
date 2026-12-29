"""desktop.execute_scenario: runs a ScenarioSpec against a native app.

What the desktop cannot do is `blocked`, and an assertion it cannot check has passed=None. Neither ever counts as a
pass. An app that crashes fails the scenario whatever the assertions say.
"""

import base64
import json
import platform
import re
import secrets
import time
from typing import Any

from omniqa_contracts.enums import EvidenceType, ExecutionResultStatus, FailureClassification
from omniqa_contracts.protocol import AssertionResult, ScenarioResult, StepResult
from omniqa_contracts.scenario import Assertion, Step, Target

from .driver import DesktopDriver, DriverError

ASSERT_SECONDS = 4.0
FIND_SECONDS = 5.0
Status = ExecutionResultStatus
Failure = FailureClassification

_CLASS = {
    "not_allowed": Failure.POLICY_BLOCKED, "stopped": Failure.CANCELLED, "human_override": Failure.CANCELLED,
    "not_installed": Failure.ENVIRONMENT_FAILURE, "no_window": Failure.ENVIRONMENT_FAILURE,
    "permission": Failure.INFRASTRUCTURE_FAILURE, "helper_failed": Failure.INFRASTRUCTURE_FAILURE,
    "app_crashed": Failure.APPLICATION_FAILURE,
}  # every other code, such as not_found, stale or obscured, is a test_defect
CRASH_WATCH_SECONDS = 2.0
_FATAL = {"not_allowed", "stopped", "human_override", "permission", "helper_failed", "app_crashed", "app_exited"}
_ALIASES = {"switch": {"switch", "checkbox", "button"}, "checkbox": {"checkbox", "switch"},
            "searchbox": {"searchbox", "textbox"}, "option": {"listitem", "menuitem"}, "treeitem": {"listitem"},
            "dialog": {"dialog", "window"}}
_FIELDS = {"textbox", "searchbox", "combobox", "slider", "spinbutton", "checkbox", "switch", "radio"}


def text_of(control: dict) -> str:
    return f"{control.get('name', '')}\n{control.get('value', '')}"


def _named(controls: list[dict], wanted: str | None, read) -> list[dict]:
    """Exact names win over partial ones, both without regard to case."""
    if wanted is None:
        return controls
    wanted = wanted.strip().casefold()
    exact = [c for c in controls if read(c).strip().casefold() == wanted]
    return exact or [c for c in controls if wanted in read(c).casefold()]


def find(controls: list[dict], target: Target) -> list[dict]:
    """Candidates in the PRD order: role and name, test id, label, text. CSS has no meaning on a desktop."""
    if target.role:
        roles = _ALIASES.get(target.role, {target.role})
        if found := _named([c for c in controls if c["role"] in roles], target.name, lambda c: c.get("name", "")):
            return found
    if target.test_id and (found := [c for c in controls if c.get("test_id") == target.test_id]):
        return found
    if target.label:
        fields = [c for c in controls if c["role"] in _FIELDS]
        if found := _named(fields, target.label, lambda c: c.get("name") or c.get("placeholder", "")):
            return found
    if target.text:
        return _named(controls, target.text, text_of)
    return []


def usable(target: Target) -> bool:
    return bool(target.role or target.test_id or target.label or target.text or target.x is not None)


class Session:
    def __init__(self, ctx, driver: DesktopDriver):
        self.ctx, self.driver, self.spec = ctx, driver, ctx.input.scenario
        self.unique = secrets.token_hex(4)
        self.vars: dict[str, str] = {}
        self.account = next((a for a in ctx.accounts if a.role == self.spec.user_role), None)
        self.before: str | None = None

    # ---- values
    def value(self, text: str) -> str:
        def one(match: re.Match) -> str:
            key = match[1].strip()
            if key == "unique":
                return self.unique
            if key in ("account.username", "account.password") and self.account:
                return getattr(self.account, key.split(".")[1])
            if key.startswith("vars.") and key[5:] in self.vars:
                return self.vars[key[5:]]
            raise DriverError("not_found", f"No value for {key}.")

        return re.sub(r"\{\{([^{}]+)\}\}", one, text)

    def safe(self, text: str) -> str:
        """Without the test account's credentials."""
        for secret in ((self.account.password, self.account.username) if self.account else ()):
            if secret:
                text = text.replace(secret, "[hidden]")
        return text

    def target(self, target: Target) -> Target:
        names = ("name", "label", "text", "test_id")
        return target.model_copy(update={n: self.value(getattr(target, n)) for n in names if getattr(target, n)})

    # ---- looking
    def one(self, target: Target) -> dict:
        """Parameters that tell the driver where to act."""
        if not usable(target):
            raise DriverError("unsupported", "A CSS selector has no meaning in a desktop app.")
        target = self.target(target)
        until = time.monotonic() + FIND_SECONDS
        while True:
            found = find(self.driver.call("snapshot")["controls"], target)
            if len(found) == 1:
                return {"control": found[0]}
            if time.monotonic() > until:
                break
            time.sleep(0.3)
        what = self.safe(target.description or target.name or target.label or target.text or target.test_id or "the control")
        if found:
            raise DriverError("ambiguous", f"{len(found)} controls match {what}.")
        if target.x is not None and target.y is not None:
            return {"at": {"x": target.x, "y": target.y}}
        raise DriverError("not_found", f"No control matches {what}.")

    def fingerprint(self) -> str:
        snapshot = self.driver.call("snapshot")
        kept = [{k: v for k, v in c.items() if k not in ("id", "focused")} for c in snapshot["controls"]]
        return json.dumps([kept, (snapshot["window"] or {}).get("title")], sort_keys=True)

    # ---- acting
    def do(self, step: Step) -> None:
        action = step.do
        if any(a.kind == "state_changed" for a in step.assertions) and action.action != "launch_app":
            self.before = self.fingerprint()
        match action.action:
            case "launch_app":
                if action.app not in self.ctx.policy.allowed_apps:
                    raise DriverError("not_allowed", f"{action.app} is not on the list of allowed apps.")
                self.driver.call("launch", timeout=60, app=action.app)
            case "click":
                self.driver.call("click", count=action.count, **self.one(action.target))
            case "hover":
                self.driver.call("hover", **self.one(action.target))
            case "fill":
                self.driver.call("fill", timeout=120, text=self.value(action.value), **self.one(action.target))
            case "set_checked":
                where = self.one(action.target)
                checked = where.get("control", {}).get("checked")
                if checked is None:
                    raise DriverError("unsupported", "This control does not say whether it is checked.")
                if checked != action.checked:
                    self.driver.call("click", **where)
            case "press":
                if action.target:
                    self.driver.call("click", **self.one(action.target))
                self.driver.call("press", key=action.key)
            case "wait_for":
                if action.milliseconds:
                    self.sleep(action.milliseconds / 1000)
                if action.target:
                    self.one(action.target)
            case "extract":
                self.extract(action)
            case other:
                raise DriverError("unsupported", f"{other} has no meaning in a desktop app.")

    def sleep(self, seconds: float) -> None:
        until = time.monotonic() + seconds
        while (left := until - time.monotonic()) > 0:
            self.driver.call("status")  # notices a cancelled job
            time.sleep(min(0.5, left))

    def extract(self, action) -> None:
        if action.source != "text":
            raise DriverError("unsupported", f"Extracting from {action.source} has no meaning in a desktop app.")
        # Desktop expressions are role=name, for example status=Total. The CSS form is for browsers.
        role, _, name = action.expression.partition("=")
        control = self.one(Target(role=role.strip(), name=name.strip() or None)).get("control") or {}
        if control.get("secure"):
            raise DriverError("unsupported", "A password field cannot be read.")
        self.vars[action.var] = control.get("value") or control.get("name", "")

    # ---- checking
    def evaluate(self, a: Assertion) -> tuple[bool | None, str, str]:
        """(passed, expected, actual). passed=None means that the desktop cannot tell."""
        if a.kind == "state_changed":
            if self.before is None:
                return None, "the app reacts", "the state before the step is unknown"
            changed = self.fingerprint() != self.before
            return changed, "the app reacts", "something changed" if changed else "nothing changed"
        if a.kind == "app_running":
            app = self.driver.call("status")["apps"][-1:]  # a crash is reported by the step itself
            if not app:
                return None, "the app runs", "no app was started"
            ended = app[0]["crashed"] or app[0].get("running") is False
            return not ended, "the app runs", "it ended" if ended else "it runs"
        if a.kind in ("text_visible", "text_absent"):
            wanted = self.value(str(a.value))
            snapshot = self.driver.call("snapshot")
            seen = any(wanted.casefold() in text_of(c).casefold() for c in snapshot["controls"])
            expected, actual = f"text: {wanted}", "visible" if seen else "not visible"
            if a.kind == "text_visible":
                return (True if seen else self.absent(snapshot)), expected, actual
            return (False if seen else self.absent(snapshot, True)), f"no {expected}", actual
        if a.kind in ("element_visible", "element_absent", "element_enabled", "element_count"):
            if not a.target or not usable(a.target):
                return None, "", "a CSS selector has no meaning in a desktop app"
            snapshot = self.driver.call("snapshot")
            found = find(snapshot["controls"], self.target(a.target))
            actual = f"{len(found)} matching"
            if a.kind == "element_visible":
                return (True if found else self.absent(snapshot)), "visible", actual
            if a.kind == "element_absent":
                return (False if found else self.absent(snapshot, True)), "absent", actual
            if a.kind == "element_enabled":
                if not found:
                    return None, "enabled", actual
                return all(c["enabled"] for c in found), "enabled", ", ".join(
                    "enabled" if c["enabled"] else "disabled" for c in found)
            if snapshot["truncated"] or a.number is None:
                return None, "", "the app has more controls than could be read"
            compare = {"eq": lambda n, m: n == m, "ne": lambda n, m: n != m, "lt": lambda n, m: n < m,
                       "lte": lambda n, m: n <= m, "gt": lambda n, m: n > m, "gte": lambda n, m: n >= m}.get(a.op)
            if not compare:
                return None, "", f"{a.op} does not compare numbers"
            return compare(len(found), a.number), f"{a.op} {a.number:g}", str(len(found))
        return None, "", f"{a.kind} cannot be checked in a desktop app"

    @staticmethod
    def absent(snapshot: dict, result: bool = False) -> bool | None:
        """Not finding something proves nothing when a part of the app could not be read."""
        return None if snapshot["truncated"] else result

    def check(self, index: int, a: Assertion) -> AssertionResult:
        until = time.monotonic() + ASSERT_SECONDS
        while True:
            passed, expected, actual = self.evaluate(a)
            unsupported = passed is None and "cannot be checked" in actual
            if passed or unsupported or time.monotonic() > until:
                return AssertionResult(step_index=index, assertion=a, passed=passed, expected=self.safe(expected),
                                       actual=self.safe(actual))
            time.sleep(0.3)

    def upload(self, type_: EvidenceType, mime_type: str, label: str, data: bytes | str, **extra: Any) -> str:
        return self.ctx.upload(type=type_, mime_type=mime_type, label=label, data=data,
                               scenario_execution_id=self.ctx.input.scenario_execution_id, extra=extra)

    def screenshot(self, label: str, index: int) -> str | None:
        try:
            png = base64.b64decode(self.driver.call("capture")["png"])
            self.ctx.live.show(png, 0, 0, mime_type="image/png")
        except DriverError as e:
            self.ctx.event("log", f"No screenshot: {e}", code=e.code)
            return None
        return self.upload(EvidenceType.SCREENSHOT, "image/png", label, png, step_index=index)


def _policy_problem(ctx) -> str | None:
    spec, policy = ctx.input.scenario, ctx.policy
    if not policy.allowed_apps:
        return "This environment allows no desktop apps."
    if spec.mutates_state and policy.autonomy == "observe":
        return "This scenario changes data, and the project only allows observing."
    if spec.destructive and not policy.allow_destructive:
        return "This scenario is destructive, and the environment does not allow that."
    return None


def _crash(s: Session) -> DriverError | None:
    crashed = next((a for a in s.driver.call("status")["apps"] if a["crashed"]), None)
    return crashed and DriverError("app_crashed", f"{crashed['app']} ended "
                                   f"({crashed['signal'] or 'exit code ' + str(crashed['exit_code'])}).")


def _late_crash(s: Session, result: ScenarioResult) -> DriverError | None:
    """An app needs a moment to die. The next step notices that; after the last step only this does."""
    until = time.monotonic() + CRASH_WATCH_SECONDS
    while not (crash := _crash(s)):
        if time.monotonic() >= until:
            return None
        time.sleep(0.1)
    if ran := [x for x in result.steps if x.status != Status.SKIPPED]:
        ran[-1].status, ran[-1].error = Status.FAILED, s.safe(str(crash))
    return crash


def _run_steps(s: Session, steps: list[Step], result: ScenarioResult) -> DriverError | None:
    """Returns the error that ended the scenario early."""
    for index, step in enumerate(steps):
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
            # An app that has just crashed can still have answered.
            if crash := _crash(s):
                raise crash
        except DriverError as e:
            error = e
            outcome.error = s.safe(str(e))
            outcome.status = Status.FAILED if e.code == "app_crashed" else Status.BLOCKED
        if error is None or error.code not in _FATAL:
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


def _conclude(result: ScenarioResult, error: DriverError | None) -> None:
    failed = [a for a in result.assertions if a.passed is False]
    if error and error.code == "app_crashed":
        result.status, result.failure_classification = Status.FAILED, Failure.APPLICATION_FAILURE
        result.summary = f"The app crashed. {error}"
    elif error:
        result.failure_classification = _CLASS.get(error.code, Failure.TEST_DEFECT)
        cancelled = result.failure_classification == Failure.CANCELLED
        result.status = Status.CANCELLED if cancelled else Status.BLOCKED
        result.summary = str(error)
    elif failed:
        result.status, result.failure_classification = Status.FAILED, Failure.APPLICATION_FAILURE
        result.summary = failed[0].assertion.description or f"Expected {failed[0].expected}; got {failed[0].actual}."
    elif unknown := [a for a in result.assertions if a.passed is None]:
        result.status, result.failure_classification = Status.BLOCKED, Failure.TEST_DEFECT
        result.summary = f"{len(unknown)} of {len(result.assertions)} checks could not be evaluated: {unknown[0].actual}."
    else:
        result.status = Status.PASSED


def execute_scenario(ctx, make_driver=DesktopDriver) -> dict:
    spec = ctx.input.scenario
    result = ScenarioResult(status=Status.BLOCKED, environment={
        "os": f"{platform.system()} {platform.release()}", "adapter": "desktop"})
    if problem := _policy_problem(ctx):
        result.failure_classification, result.summary = Failure.POLICY_BLOCKED, problem
        return result.model_dump(mode="json")

    started = time.monotonic()
    driver = None
    try:
        driver = make_driver(tick=ctx.check_cancelled)  # raises when cancelled or out of time
        session = Session(ctx, driver)
        driver.call("init", allowed_apps=ctx.policy.allowed_apps)
        error = _run_steps(session, spec.steps, result)
        if error is None or error.code not in _FATAL:
            error = _late_crash(session, result) or error
        _conclude(result, error)
        if spec.cleanup and (error is None or error.code not in _FATAL):
            cleanup = ScenarioResult(status=Status.PASSED)
            result.cleanup_ok = _run_steps(session, spec.cleanup, cleanup) is None
        _logs(session, result)
    except DriverError as e:
        _conclude(result, e)
    finally:
        if driver:
            driver.close()
        ctx.usage["desktop_seconds"] = ctx.usage.get("desktop_seconds", 0) + time.monotonic() - started
    return result.model_dump(mode="json")


def _logs(session: Session, result: ScenarioResult) -> None:
    try:
        apps = session.driver.call("status")["apps"]
    except DriverError:
        return
    if text := "\n".join(f"== {a['app']}\n{a['stderr']}" for a in apps if a["stderr"]):
        session.upload(EvidenceType.CONSOLE_LOG, "text/plain", "App error output", session.safe(text))
