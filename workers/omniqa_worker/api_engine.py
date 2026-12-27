"""API scenarios without a browser."""

from omniqa_contracts.scenario import Assertion, Extract, HttpRequest, Login, Navigate, WaitFor

from .common import route_of
from .errors import TestDefect
from .runtime import JobContext
from .scenario_runner import ScenarioRunner, Verdict, regex_found


class ApiRunner(ScenarioRunner):
    def perform(self, action) -> None:
        if isinstance(action, HttpRequest):
            self.responses = self.http.send(action, self.login.auth(action.auth_role or self.role))
        elif isinstance(action, Navigate):
            self.responses = self.http.send(HttpRequest(method="GET", url=action.url), self.login.auth(self.role))
        elif isinstance(action, Login):
            self.login.auth(action.role)
            self.role = action.role
        elif isinstance(action, Extract):
            self.extract(action, self.responses[-1].body if self.responses else None)
        elif isinstance(action, WaitFor) and action.milliseconds is not None:
            self.ctx._cancel.wait(action.milliseconds / 1000)
        else:
            raise TestDefect(f"The API engine cannot perform {action.action}")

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
        raise TestDefect(f"The API engine cannot check {a.kind}")

    def finish(self) -> None:
        self.result.requests = [{k: x[k] for k in ("method", "route", "status")} for x in self.http.log]
        self.result.failed_requests = [
            {"method": x["method"], "url": x["url"], "route": route_of(x["url"]), "status": x["status"], "body": x["body"]}
            for x in self.http.log if x["status"] >= 500]
        self.upload_network_log([{k: v for k, v in x.items() if k != "body"} for x in self.http.log])


def execute_scenario(ctx: JobContext) -> dict:
    return ApiRunner(ctx).run().model_dump(mode="json")
