"""API scenarios without a browser."""

from omniqa_contracts.scenario import (
    Assertion,
    Conditions,
    Extract,
    Fault,
    HttpRequest,
    Login,
    Navigate,
    Together,
    UseSession,
    WaitFor,
)

from .common import route_of
from .errors import TestDefect
from .http_client import Auth, signed_out
from .runtime import JobContext
from .scenario_runner import ScenarioRunner, Verdict, regex_found, unsupported_check, unsupported_step


class ApiRunner(ScenarioRunner):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.replaced: list[dict] = []  # log entries of a first try that a second body made up for

    def perform(self, action) -> None:
        if isinstance(action, HttpRequest):
            self.responses = self._send(action, action.auth_role or self.role)
        elif isinstance(action, Together):
            self.responses = self.send_group(action, lambda r: r.auth_role or self.role, self._identity)
        elif isinstance(action, Navigate):
            self.responses = self._send(HttpRequest(method="GET", url=action.url), self.role)
        elif isinstance(action, Login):
            self.login.auth(action.role)
            self.role = action.role
            self.guest = Auth() if self.guest is not None else None
        elif isinstance(action, Extract):
            if action.source == "number" and action.expression:
                raise TestDefect("The API engine cannot look for a CSS selector. Read the number with the source json, or leave the "
                                 "expression empty for the first number in the answer")
            self.extract(action, self.responses[-1].body if self.responses else None)
        elif isinstance(action, WaitFor) and action.milliseconds is not None:
            self.ctx._cancel.wait(action.milliseconds / 1000)
        elif isinstance(action, Conditions | Fault):
            raise TestDefect(f"The step {action.action!r} changes the connection of a browser, so it works only in browser scenarios")
        else:
            raise unsupported_step(action.action, "API")

    def open_session(self, a: UseSession, origin: dict) -> None:
        if a.same_user_tab:
            raise TestDefect("A second tab works only in browser scenarios. Without same_user_tab the session is a visitor of its own")
        if a.role:
            self.login.auth(a.role)
            self.role = a.role

    def _identity(self, role: str | None) -> Auth:
        return self.login.auth(role) if role else self.guest if self.guest is not None else Auth()

    def _send(self, action: HttpRequest, role: str | None):
        before = len(self.http.log)
        results = self._send_once(action, role)
        if action.otherwise is None or action.repeat > 1 or results[-1].status < 400 or signed_out(results[-1]):
            return results
        second = self._send_once(action.model_copy(update={"json_body": action.otherwise, "otherwise": None}), role)
        if second[-1].status >= 400:
            return results
        # The record exists now. The checks of this scenario are about something else than the first try.
        self.replaced += self.http.log[before:-len(second)]
        return second

    def server_errors(self):
        return [x for x in super().server_errors() if not any(x is y for y in self.replaced)]

    def _send_once(self, action: HttpRequest, role: str | None):
        if role is None and self.guest is not None:
            return self.http.send(action, self.guest)
        return self.send_as(action, role)

    def check(self, a: Assertion) -> Verdict:
        if (verdict := self.check_http(a)) is not None:
            return verdict
        if a.kind == "no_server_error":
            bad = self.server_errors()
            return not bad, "no 5xx response", f"{bad[0]['method']} {bad[0]['route']} -> {bad[0]['status']}" if bad else "none"
        if not self.responses:
            return None, a.description or a.kind, "no response was recorded"
        last = self.responses[-1]
        if a.kind in ("text_visible", "text_absent"):
            found = str(a.value).lower() in last.body.lower()
            want = a.kind == "text_visible"
            return found == want, f"body {'contains' if want else 'does not contain'} {a.value!r}", "found" if found else "not found"
        if a.kind in ("url_matches", "url_not_matches"):
            return regex_found(str(a.value), last.url) == (a.kind == "url_matches"), f"{a.kind} {a.value}", last.url
        raise unsupported_check(a.kind, "API")

    def finish(self) -> None:
        self.result.requests = [{k: x[k] for k in ("method", "route", "status")} for x in self.http.log]
        self.result.failed_requests = [
            {"method": x["method"], "url": x["url"], "route": route_of(x["url"]), "status": x["status"], "body": x["body"]}
            for x in self.http.log if x["status"] >= 500]
        self.upload_network_log([{k: v for k, v in x.items() if k != "body"} for x in self.http.log])


def execute_scenario(ctx: JobContext) -> dict:
    return ApiRunner(ctx).run().model_dump(mode="json")
