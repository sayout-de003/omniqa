"""Step loop shared by the browser and API engines.

Result rules:
  a failed assertion                    -> failed, application_failure
  an action that cannot be performed    -> blocked, with the reason; never an application failure
  an assertion that cannot be evaluated -> passed=None, and the scenario is blocked unless another one failed
"""

import re
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import jsonschema
from omniqa_contracts.enums import (
    Autonomy,
    EvidenceType,
    TestCategory,
)
from omniqa_contracts.enums import ExecutionResultStatus as Status
from omniqa_contracts.enums import FailureClassification as F
from omniqa_contracts.protocol import AssertionResult, ScenarioResult, StepResult
from omniqa_contracts.scenario import Assertion, Extract, Fill, HttpRequest, ScenarioSpec, Step, Upload

from .common import MISSING, Placeholders, compare, json_path
from .config import VERSION
from .errors import (
    EnvironmentFailure,
    InfrastructureError,
    JobCancelled,
    PolicyBlocked,
    SignInNotAccepted,
    TestDefect,
    WorkerError,
)
from .http_client import (
    Auth,
    HttpClient,
    HttpLogin,
    HttpResult,
    expects_refusal,
    looks_like_attack,
    needs_a_token,
    own_identity,
    signed_out,
)
from .runtime import JobContext, LeaseLost

# When one of these cannot be evaluated, the rest of the scenario has no meaning.
PRECONDITIONS = {"submit_accepted", "record_found", "record_shows", "record_count"}
Verdict = tuple[bool | None, str, str]  # passed, expected, actual


def short(v: Any) -> str:
    return "nothing" if v is MISSING else str(v)[:300]


class ScenarioRunner:
    def __init__(self, ctx: JobContext):
        self.ctx = ctx
        self.spec: ScenarioSpec = ctx.input.scenario
        self.base_url: str = ctx.input.base_url
        self.execution_id: str = ctx.input.scenario_execution_id
        self.values = Placeholders(account=ctx.account(self.spec.user_role), data=self.spec.test_data)
        self.http = HttpClient(ctx, self.base_url)
        self.login = HttpLogin(self.http)
        self.role: str | None = None
        self.responses: list[HttpResult] = []  # of the last http_request
        self.step: Step = self.spec.steps[0]  # the one being performed
        self.result = ScenarioResult(status=Status.PASSED, environment={"worker_version": VERSION})

    # ---- engine hooks
    def prepare(self) -> None: ...

    def perform(self, action: Any) -> None:
        raise NotImplementedError

    def check(self, a: Assertion) -> Verdict:
        raise NotImplementedError

    def after_step(self, index: int, step: Step, result: StepResult) -> None: ...

    def finish(self) -> None: ...

    def current_url(self) -> str | None:
        return None

    # ---- policy
    def enforce_policy(self) -> None:
        p, s = self.ctx.policy, self.spec
        actions = [step.do for step in [*s.steps, *s.cleanup]]
        writes = any(isinstance(a, HttpRequest) and a.method not in ("GET", "HEAD", "OPTIONS") for a in actions)
        if p.autonomy == Autonomy.OBSERVE and (s.mutates_state or s.destructive or writes):
            raise PolicyBlocked("The project is in Observe mode and this scenario changes data")
        if s.destructive and not p.allow_destructive:
            raise PolicyBlocked("This scenario is destructive and the environment does not allow that")
        if s.category == TestCategory.SECURITY and not p.allow_security_active:
            typed = [a.value for a in actions if isinstance(a, Fill)] + [a.content for a in actions if isinstance(a, Upload)]
            typed += [f"{a.url} {a.query} {a.json_body} {a.form_body} {a.raw_body}" for a in actions
                      if isinstance(a, HttpRequest)]
            if any(looks_like_attack(t) for t in typed):
                raise PolicyBlocked("Active security tests are not allowed in this environment")

    # ---- run
    def run(self) -> ScenarioResult:
        r = self.result
        try:
            self.enforce_policy()
            self.prepare()
            self._steps()
        except (JobCancelled, LeaseLost, InfrastructureError):
            raise
        except WorkerError as e:
            self._block(e.classification, str(e))
        if self.spec.cleanup and r.failure_classification != F.POLICY_BLOCKED:
            self._cleanup()
        self.finish()
        if r.status == Status.PASSED and any(x.passed is None for x in r.assertions):
            why = next(x for x in r.assertions if x.passed is None)
            self._block(F.TEST_DEFECT, f"A check could not be evaluated: {why.expected}: {why.actual}")
        r.summary = r.summary or f"{len(r.assertions)} checks passed"
        return r

    def _block(self, why: F, message: str) -> None:
        if self.result.status == Status.FAILED:
            return  # the application failure was established first
        self.result.status, self.result.failure_classification = Status.BLOCKED, why
        self.result.summary = message[:500]

    def _steps(self) -> None:
        halted = False
        for i, raw in enumerate(self.spec.steps):
            if halted:
                self.result.steps.append(StepResult(index=i, title=raw.title, status=Status.SKIPPED))
                continue
            self.ctx.check_cancelled()
            self.ctx.event("step.planned", raw.title, index=i, action=raw.do.action)
            started = time.monotonic()
            step_result = StepResult(index=i, title=raw.title, status=Status.PASSED)
            self.result.steps.append(step_result)
            self.step = raw
            try:
                self.perform(self.values.model(raw.do))
            except (JobCancelled, LeaseLost, InfrastructureError):
                raise
            except WorkerError as e:
                step_result.error = str(e)[:1000]
                step_result.status = Status.SKIPPED if raw.optional else Status.BLOCKED
                if not raw.optional:
                    self._block(e.classification, f"Step {i + 1} ({raw.title}): {e}")
                    halted = True
                if isinstance(e, SignInNotAccepted):
                    self.result.assertions += [AssertionResult(
                        step_index=i, assertion=a, passed=None, expected=a.description or a.kind,
                        actual=f"not evaluated: {e}") for a in raw.assertions]
            if step_result.status == Status.PASSED:
                for a in raw.assertions:
                    outcome = self._assert(i, a)
                    if outcome.passed is False:
                        step_result.status = Status.FAILED
                    elif outcome.passed is None and a.kind in PRECONDITIONS and step_result.status == Status.PASSED:
                        step_result.status, step_result.error = Status.BLOCKED, outcome.actual[:1000]
                if step_result.status == Status.FAILED:
                    halted = True
                    self.result.status = Status.FAILED
                    self.result.failure_classification = F.APPLICATION_FAILURE
                    bad = next(x for x in self.result.assertions if x.step_index == i and x.passed is False)
                    self.result.summary = (f"Step {i + 1} ({raw.title}): expected {bad.expected}, "
                                           f"but got {bad.actual}")[:500]
                elif step_result.status == Status.BLOCKED:
                    halted = True
                    self._block(F.TEST_DEFECT, f"Step {i + 1} ({raw.title}) could not be evaluated: {step_result.error}")
            step_result.duration_ms = round((time.monotonic() - started) * 1000, 1)
            step_result.url = self.current_url()
            self.after_step(i, raw, step_result)
            self.ctx.event("step.observed", f"{raw.title}: {step_result.status}", index=i, error=step_result.error,
                           url=step_result.url, screenshot=step_result.screenshot_evidence_id)

    def _assert(self, index: int, raw: Assertion) -> AssertionResult:
        try:
            a = self.values.model(raw)
            passed, expected, actual = self.check(a)
        except (JobCancelled, LeaseLost, InfrastructureError):
            raise
        except WorkerError as e:
            a, passed, expected, actual = raw, None, raw.description or raw.kind, f"not evaluated: {e}"
        result = AssertionResult(step_index=index, assertion=a, passed=passed, expected=expected, actual=actual)
        self.result.assertions.append(result)
        return result

    def _cleanup(self) -> None:
        self.result.cleanup_ok = True
        for step in self.spec.cleanup:
            self.ctx.check_cancelled()
            self.step = step
            try:
                self.perform(self.values.model(step.do))
            except (JobCancelled, LeaseLost):
                raise
            except WorkerError as e:
                if not step.optional:
                    self.result.cleanup_ok = False
                    self.ctx.event("cleanup.failed", f"{step.title}: {e}")

    # ---- shared actions and checks
    def send_as(self, action: HttpRequest, role: str | None, page: Callable[[], Auth] | None = None) -> list[HttpResult]:
        """An application that answers a signed-in role as a stranger did not accept the sign-in, so nothing was tested.
        It is a result only if the step expects it, or if the same sign-in was accepted earlier in this job."""
        expected = expects_refusal(self.step.assertions)
        results = self.login.send(action, role, page, expected)
        # An API that wants a token refuses everyone who comes with cookies. That must not pass as "access denied".
        unproven = "Authorization" not in self.login.last_auth.headers and all(map(needs_a_token, results))
        if (role and all(map(signed_out, results)) and not own_identity(action)
                and (unproven or not expects_refusal(self.step.assertions, max(results[0].status, 300)))
                and not self.login.demonstrated(role)):
            raise SignInNotAccepted(f"The API did not accept the sign-in as {role}")
        return results

    def extract(self, a: Extract, text: str | None = None) -> None:
        if a.source == "url":
            value: Any = self.current_url() or (self.responses[-1].url if self.responses else MISSING)
        elif a.source == "header":
            found = {k.lower(): v for k, v in self.responses[-1].headers.items()} if self.responses else {}
            value = found.get(a.expression.lower(), MISSING)
        elif a.source == "json":
            value = json_path(self.responses[-1].json, a.expression) if self.responses else MISSING
        else:
            value = text if text is not None else MISSING
        if value is MISSING or isinstance(value, dict | list):
            raise TestDefect(f"Nothing to extract for {a.var} ({a.source} {a.expression})")
        self.values.vars[a.var] = str(value)

    def check_http(self, a: Assertion) -> Verdict | None:
        """Checks on the last http_request; None when the kind is not an HTTP one."""
        kinds = {"http_status", "json_path", "json_schema", "header_present", "same_status_all", "count_success",
                 "response_time_ms"}
        if a.kind not in kinds:
            return None
        if not self.responses:
            return None, a.description or a.kind, "no response was recorded"
        last = self.responses[-1]
        if a.kind == "http_status":
            if a.one_of:
                return last.status in a.one_of, f"status in {a.one_of}", str(last.status)
            return compare(a.op, last.status, a.number), f"status {a.op} {a.number:g}" if a.number else "", str(last.status)
        if a.kind == "same_status_all":
            got = [r.status for r in self.responses]
            return all(s in (a.one_of or []) for s in got), f"every status in {a.one_of}", str(got)
        if a.kind == "count_success":
            n = sum(200 <= r.status < 300 for r in self.responses)
            return compare(a.op, n, a.number), f"successful responses {a.op} {a.number}", str(n)
        if a.kind == "response_time_ms":
            return compare(a.op, last.ms, a.number), f"response time {a.op} {a.number} ms", f"{last.ms:.0f} ms"
        if a.kind == "header_present":
            names = {k.lower() for k in last.headers}
            return str(a.value).lower() in names, f"header {a.value}", "present" if str(a.value).lower() in names else "missing"
        if a.kind == "json_path":
            value = json_path(last.json, a.expression) if last.json is not MISSING else MISSING
            expected = a.value if a.value is not None or a.number is None else a.number
            return compare(a.op, value, expected), f"{a.expression} {a.op} {short(expected)}", short(value)
        if last.json is MISSING:
            return False, "a JSON body that matches the schema", "the body is not JSON"
        try:
            error = jsonschema.exceptions.best_match(
                jsonschema.Draft202012Validator(a.json_schema or {}).iter_errors(last.json))
        except Exception as e:  # noqa: BLE001 - unresolvable reference or invalid schema: the test is at fault
            return None, "body matches the schema", f"the schema is not usable: {type(e).__name__}"
        if error is None:
            return True, "body matches the schema", "matches"
        return False, "body matches the schema", f"{error.json_path}: {error.message}"[:300]

    def server_errors(self) -> list[dict[str, Any]]:
        return [x for x in self.http.log if x["status"] >= 500]

    def upload_network_log(self, entries: list[dict[str, Any]]) -> None:
        if entries:
            self.ctx.upload_json(EvidenceType.NETWORK_LOG, {"captured_at": datetime.now().astimezone().isoformat(),
                                                            "requests": entries[-500:]},
                                 "Network log", scenario_execution_id=self.execution_id)


def regex_found(pattern: str, text: str) -> bool:
    try:
        return re.search(pattern, text) is not None
    except re.error as e:
        raise TestDefect(f"Invalid pattern: {e}") from None


_MOBILE_STEPS = {"swipe", "device", "open_link"}
_NATIVE = {"launch_app", "app_running"}


def unsupported_step(action: str, engine: str) -> TestDefect:
    if action in _MOBILE_STEPS:
        return TestDefect(f"The step {action!r} works only on a phone or tablet. Set the scenario's adapter to android or ios")
    if action in _NATIVE:
        return TestDefect(f"The step {action!r} works only for desktop and mobile apps, not in the {engine} engine")
    return TestDefect(f"The {engine} engine cannot perform the step {action!r}")


def unsupported_check(kind: str, engine: str) -> TestDefect:
    where = "only for desktop and mobile apps" if kind in _NATIVE else f"not in the {engine} engine"
    return TestDefect(f"The check {kind!r} works {where}")


def unreachable(message: str) -> EnvironmentFailure:
    return EnvironmentFailure(f"The application is not reachable: {message}")
