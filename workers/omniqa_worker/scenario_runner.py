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
from omniqa_contracts.expressions import InvalidExpression, NotEvaluable, parse_expression
from omniqa_contracts.protocol import AssertionResult, ScenarioResult, StepResult
from omniqa_contracts.scenario import (
    Assertion,
    Extract,
    Fill,
    HttpRequest,
    ScenarioSpec,
    Step,
    Together,
    Upload,
    UseSession,
    http_requests,
)

from .amounts import read_number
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
from .together import MAX_TOGETHER, send_together

# When one of these cannot be evaluated, the rest of the scenario has no meaning.
MAX_SESSIONS = 6
PRECONDITIONS = {"submit_accepted", "record_found", "record_shows", "record_count"}
Verdict = tuple[bool | None, str, str]  # passed, expected, actual


def short(v: Any) -> str:
    return "nothing" if v is MISSING else str(v)[:300]


class ScenarioRunner:
    # What belongs to one visitor of the scenario. use_session puts it away and brings it back.
    PER_SESSION: tuple[str, ...] = ("role", "login", "responses", "guest")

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
        if self.spec.persona:
            self.result.environment["persona"] = self.spec.persona
        self.session = "main"
        self.sessions: dict[str, dict[str, Any]] = {}  # the visitors who are not acting now
        # Cookies of a visitor who is not signed in. Without use_session every such request comes from a stranger.
        several = any(isinstance(x.do, UseSession) for x in [*self.spec.steps, *self.spec.cleanup])
        self.guest: Auth | None = Auth() if several else None

    # ---- engine hooks
    def prepare(self) -> None: ...

    def perform(self, action: Any) -> None:
        raise NotImplementedError

    def check(self, a: Assertion) -> Verdict:
        raise NotImplementedError

    def open_session(self, a: UseSession, origin: dict[str, Any]) -> None:
        """Prepares the fields in PER_SESSION for a new visitor. The base class has set its own already. `origin` holds
        those of the visitor who acted until now."""

    def session_changed(self) -> None: ...

    def before_cleanup(self) -> None: ...

    def after_step(self, index: int, step: Step, result: StepResult) -> None: ...

    def finish(self) -> None: ...

    def current_url(self) -> str | None:
        return None

    # ---- policy
    def enforce_policy(self) -> None:
        p, s = self.ctx.policy, self.spec
        actions = [step.do for step in [*s.steps, *s.cleanup]]
        requests = [r for a in actions for r in http_requests(a)]
        writes = any(r.method not in ("GET", "HEAD", "OPTIONS") for r in requests)
        if p.autonomy == Autonomy.OBSERVE and (s.mutates_state or s.destructive or writes):
            raise PolicyBlocked("The project is in Observe mode and this scenario changes data")
        if s.destructive and not p.allow_destructive:
            raise PolicyBlocked("This scenario is destructive and the environment does not allow that")
        if s.category == TestCategory.SECURITY and not p.allow_security_active:
            typed = [a.value for a in actions if isinstance(a, Fill)] + [a.content for a in actions if isinstance(a, Upload)]
            typed += [f"{a.url} {a.query} {a.json_body} {a.form_body} {a.raw_body}" for a in requests]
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
                self._do(raw)
            except (JobCancelled, LeaseLost, InfrastructureError):
                raise
            except WorkerError as e:
                step_result.error = str(e)[:1000]
                # As the wrong visitor, every later step would mean something else.
                optional = raw.optional and not isinstance(raw.do, UseSession)
                step_result.status = Status.SKIPPED if optional else Status.BLOCKED
                if not optional:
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
                failed = [x for x in self.result.assertions if x.step_index == i and x.passed is False]
                if raw.setup and failed and all(x.assertion.oracle != "universal" for x in failed):
                    # The situation could not be prepared, so its checks say nothing about the application.
                    for x in failed:
                        x.passed = None
                    step_result.status = Status.BLOCKED
                    step_result.error = f"the situation was not reached: expected {failed[0].expected}, but got {failed[0].actual}"[:1000]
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

    def _do(self, step: Step) -> None:
        if isinstance(step.do, Extract):  # a value that cannot be read again must not stay as it was
            self.values.vars.pop(step.do.var, None)
            self.values.keep_type(step.do.var, None)
        action = self.values.model(step.do)
        if isinstance(action, UseSession):
            self.use_session(action)
        else:
            self.perform(action)

    # ---- several visitors
    def _put_away(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in self.PER_SESSION} | {"account": self.values.account}

    def _bring_back(self, name: str, state: dict[str, Any]) -> None:
        for field_name in self.PER_SESSION:
            setattr(self, field_name, state[field_name])
        self.values.account = state["account"]
        self.session = self.http.session = name
        self.session_changed()

    def use_session(self, a: UseSession) -> None:
        known = a.name == self.session or a.name in self.sessions
        role = self.role if a.name == self.session else self.sessions[a.name]["role"] if known else None
        if known and a.role and a.role != role:
            raise TestDefect(f"The session {a.name} is already open as {role or 'a guest'}. Use a login step to change that")
        if a.name == self.session:
            return
        left, state = self.session, self._put_away()
        if known:
            self.sessions[left] = state
            self._bring_back(a.name, self.sessions.pop(a.name))
            return
        if len(self.sessions) + 1 >= MAX_SESSIONS:
            raise TestDefect(f"A scenario can use at most {MAX_SESSIONS} sessions")
        if a.role and self.ctx.account(a.role) is None:
            raise EnvironmentFailure(f"No test account is stored for the role {a.role}")
        self.sessions[left] = state
        self.login, self.responses, self.guest = HttpLogin(self.http), [], Auth()
        self.role = None
        # A guest may still type the credentials of the scenario's role into a form.
        self.values.account = self.ctx.account(a.role or self.spec.user_role)
        self.session = self.http.session = a.name
        try:
            self.open_session(a, state)
        except BaseException:
            self._bring_back(left, self.sessions.pop(left))
            raise
        self.ctx.event("session.opened", f"Continuing as {a.name}", role=a.role or "guest", same_user_tab=a.same_user_tab)

    def _assert(self, index: int, raw: Assertion) -> AssertionResult:
        try:
            if raw.kind == "expression":  # it names its values itself; text from a page must never become a part of it
                a, (passed, expected, actual) = raw, self.check_expression(raw)
            else:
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
        try:
            if self.session != "main":  # wherever the scenario stopped, its cleanup starts from the same place
                self.use_session(UseSession(name="main"))
            self.before_cleanup()
        except JobCancelled:
            raise
        except WorkerError as e:
            self.result.cleanup_ok = False
            self.ctx.event("cleanup.failed", str(e))
            return
        for step in self.spec.cleanup:
            self.ctx.check_cancelled()
            self.step = step
            try:
                self._do(step)
            except (JobCancelled, LeaseLost):
                raise
            except WorkerError as e:
                if not step.optional or isinstance(step.do, UseSession):
                    self.result.cleanup_ok = False
                    self.ctx.event("cleanup.failed", f"{step.title}: {e}")
                if isinstance(step.do, UseSession):
                    break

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

    def send_group(self, a: Together, role_of: Callable[[HttpRequest], str | None],
                   identity: Callable[[str | None], Auth]) -> list[HttpResult]:
        """All requests of a `together` step. Each role signs in before the first one leaves."""
        requests = [r.model_copy(update={"repeat": 1, "concurrent": False}) for r in a.requests for _ in range(r.repeat)]
        if len(requests) > MAX_TOGETHER:
            raise TestDefect(f"At most {MAX_TOGETHER} requests can be sent at the same moment, not {len(requests)}")
        roles = [role_of(r) for r in requests]
        who = {role: identity(role) for role in dict.fromkeys(roles)}
        results = send_together(self.http, [(r, who[role]) for r, role in zip(requests, roles, strict=True)])
        # "At most one succeeds" is also true when the sign-in was refused, so only a check on the status counts here.
        expected = expects_refusal([x for x in self.step.assertions if x.kind != "count_success"])
        for role in filter(None, who):
            mine = [(r, x) for r, x, owner in zip(requests, results, roles, strict=True) if owner == role]
            if (all(signed_out(x) and not own_identity(r) for r, x in mine) and not expected
                    and not self.login.demonstrated(role)):
                raise SignInNotAccepted(f"The API did not accept the sign-in as {role}")
        return results

    def check_expression(self, a: Assertion) -> Verdict:
        try:
            expression = parse_expression(a.expression or "")
        except InvalidExpression as e:
            raise TestDefect(str(e)) from None
        values = self.values.vars
        try:
            holds = expression.evaluate(values)
        except NotEvaluable as e:
            return None, expression.text, str(e)
        return holds, expression.text, ", ".join(f"{n} = {short(values[n])}" for n in sorted(expression.names)) or str(holds).lower()

    def extract(self, a: Extract, text: str | None = None, lang: str = "") -> None:
        """`text` is what the engine read for the sources text and number, `lang` the language that the page declares."""
        if a.source == "url":
            value: Any = self.current_url() or (self.responses[-1].url if self.responses else MISSING)
        elif a.source == "header":
            found = {k.lower(): v for k, v in self.responses[-1].headers.items()} if self.responses else {}
            value = found.get(a.expression.lower(), MISSING)
        elif a.source == "json":
            value = json_path(self.responses[-1].json, a.expression) if self.responses else MISSING
        elif a.source == "json_length":
            found = json_path(self.responses[-1].json, a.expression) if self.responses else MISSING
            if not isinstance(found, list):
                raise TestDefect(f"There is no list to count for {a.var} (json_length {a.expression})")
            value = len(found)
        elif a.source == "number":
            if text is None:
                raise TestDefect(f"There is no text to read a number from for {a.var}")
            value = format(read_number(text, lang), "f")
        else:
            value = text if text is not None else MISSING
        if value is MISSING or isinstance(value, dict | list):
            raise TestDefect(f"Nothing to extract for {a.var} ({a.source} {a.expression})")
        self.values.vars[a.var] = str(value)
        self.values.keep_type(a.var, value)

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

    def upload_network_log(self, entries: list[dict[str, Any]], injected: list[dict[str, Any]] = ()) -> None:
        """`injected`: answers that the scenario replaced, so that nobody takes them for the application's."""
        if entries or injected:
            self.ctx.upload_json(EvidenceType.NETWORK_LOG, {"captured_at": datetime.now().astimezone().isoformat(),
                                                            "requests": entries[-500:],
                                                            **({"injected": list(injected)} if injected else {})},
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
