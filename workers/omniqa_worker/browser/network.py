"""The connection between one visitor's browser and the application: slow, offline, and answers that are replaced.

Everything happens in Playwright's routing, in front of the filtering proxy and never instead of it: a request that goes
on goes through the proxy, also the one whose answer is thrown away. Only the application's own allowed hosts are touched.

What is replaced here is the test's doing. It is recorded, and it never counts against the application.
"""

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

from omniqa_contracts.scenario import Fault
from playwright.sync_api import BrowserContext, Request, Route
from playwright.sync_api import Error as PlaywrightError

from ..common import route_of
from ..errors import EnvironmentFailure, PolicyBlocked, TestDefect, WorkerError
from ..proxy import HEADER

if TYPE_CHECKING:
    from .session import BrowserSession

SLOW_MS = 600  # added to every request, about a weak mobile connection
HOLD_MS = 20_000  # an answer that never comes; then the connection ends, as a gateway would end it
FETCH_MS = 25_000
_ASSETS = {"image", "stylesheet", "font", "media", "script", "manifest", "texttrack"}
_BROKEN_JSON = '{"data": [{"id": 1, "na'


def url_matcher(pattern: str) -> re.Pattern[str]:
    """`*` stands for anything, and the pattern may stand anywhere in the path."""
    return re.compile(".*".join(re.escape(unquote(part)) for part in pattern.split("*")), re.S)


@dataclass
class Rule:
    fault: Fault
    pattern: re.Pattern[str]
    left: int
    used: int = 0

    def matches(self, method: str, url: str, resource_type: str) -> bool:
        if self.left <= 0:
            return False
        if self.fault.method:
            if method != self.fault.method.upper():
                return False
        elif method == "OPTIONS":  # a preflight is not the request that the scenario means
            return False
        if not self.fault.url_pattern.strip("*/") and resource_type in _ASSETS:
            return False
        p = urlsplit(url)
        path = unquote(p.path or "/")
        return bool(self.pattern.search(f"{path}?{unquote(p.query)}" if "?" in self.fault.url_pattern else path))


class Traffic:
    def __init__(self, s: "BrowserSession", base: str = "normal"):
        self.s = s
        self.base = base  # what "normal" means for this visitor; a persona may have a slow connection
        self.network = base
        self.rules: list[Rule] = []
        self.injected: list[dict[str, Any]] = []  # evidence, one entry for each replaced answer
        self.replaced: dict[Request, str] = {}
        self.delayed: dict[Request, float] = {}  # milliseconds that a request waited here
        self.tainted: str | None = None  # why an error in the open document may be the test's doing
        self.problem: WorkerError | None = None  # found inside a handler, raised by the step

    # ---- control
    def attach(self, context: BrowserContext, route: bool) -> None:
        """Called for every new context of the visitor, before the rules of Observe mode, which therefore come first."""
        if route:
            context.route(self._mine, self._handle)
        if self.network == "offline":
            context.set_offline(True)

    def set_network(self, network: str) -> None:
        network = self.base if network == "normal" else network
        if (network == "offline") != (self.network == "offline"):
            self.s.context.set_offline(network == "offline")
        self.network = network
        if network == "offline":
            self.tainted = "the scenario took the browser offline"

    def add(self, f: Fault) -> None:
        pattern = f.url_pattern
        if re.match(r"[a-z]+://", pattern, re.I):
            if not self.s.in_scope(pattern.replace("*", "x")):
                raise PolicyBlocked("A fault can only replace answers of the environment's allowed hosts")
            p = urlsplit(pattern)
            pattern = (p.path or "/") + (f"?{p.query}" if p.query else "")
        elif "://" in pattern or pattern.startswith("//"):
            raise TestDefect(f"The fault needs a part of a path, not {pattern!r}")
        self.rules.append(Rule(f.model_copy(update={"url_pattern": pattern}), url_matcher(pattern), f.times))

    def clear(self) -> None:
        """For the cleanup steps, which need the application as it is."""
        for rule in self.rules:
            rule.left = 0
        self.base = "normal"
        if self.s.context is not None and self.network != "normal":
            self.set_network("normal")

    def unused(self) -> list[str]:
        return [f"{x.fault.method or 'any'} {x.fault.url_pattern}" for x in self.rules if not x.used]

    def explains(self, url: str) -> str | None:
        """Why this document could not be opened, if the test itself prevented it."""
        if self.network == "offline":
            return "the scenario took the browser offline"
        last = self.injected[-1] if self.injected else None
        if last and last["route"] == route_of(url) and last["answer"] in ("timeout", "dropped", "after_send"):
            return "a fault step replaced its answer. Use a fault for the requests that a page sends"
        return None

    def document_loaded(self) -> None:
        """A fresh document from the application starts without the consequences of an earlier fault."""
        if self.network != "offline":
            self.tainted = None

    # ---- routing
    def _mine(self, url: str) -> bool:
        return url.startswith(("http:", "https:")) and self.s.in_scope(url)

    def _handle(self, route: Route, r: Request) -> None:
        # Without a connection there is no answer that could be replaced.
        rule = None if self.network == "offline" else next(
            (x for x in self.rules if x.matches(r.method, r.url, r.resource_type)), None)
        if rule:  # before anything waits: other requests are handled in the meantime
            rule.left -= 1
            rule.used += 1
        try:
            if self.network == "slow":
                started = time.monotonic()
                self._wait(SLOW_MS)
                self.delayed[r] = (time.monotonic() - started) * 1000
            if rule:
                self._replace(route, r, rule.fault.answer)
            else:
                route.fallback()
        except PlaywrightError:  # the page or the context was closed in the meantime
            pass

    def _wait(self, milliseconds: int) -> None:
        try:
            self.s.page.wait_for_timeout(milliseconds)
        except PlaywrightError:  # that page is gone, but the request may belong to another one
            pass

    def _replace(self, route: Route, r: Request, answer: str) -> None:
        self.replaced[r] = answer
        note = {"method": r.method, "url": r.url, "route": route_of(r.url), "answer": answer, "session": self.s.name,
                "reached_application": answer == "after_send"}
        self.injected.append(note)
        self.tainted = f"the scenario replaced the answer to {r.method} {note['route']}"
        self.s.ctx.event("fault.injected", f"{answer} for {r.method} {note['route']}", session=self.s.name)
        if answer == "timeout":
            self._wait(HOLD_MS)
            route.abort("timedout")
        elif answer == "dropped":
            route.abort("connectionreset")
        elif answer == "after_send":
            self._lose_answer(route, r, note)
        else:
            self._fulfill(route, r, answer)

    def _fulfill(self, route: Route, r: Request, answer: str) -> None:
        page = r.resource_type == "document"
        status = {"error_500": 500, "error_503": 503}.get(answer, 200)
        if answer == "empty":
            body = ""
        elif answer == "malformed":
            body = "<!doctype html><html><body><div" if page else _BROKEN_JSON
        else:
            text = "Internal Server Error" if status == 500 else "Service Unavailable"
            body = f"<!doctype html><title>{text}</title><h1>{text}</h1>" if page else f'{{"error": "{text}"}}'
        headers = {"content-type": "text/html" if page else "application/json", "cache-control": "no-store"}
        if status == 503:
            headers["retry-after"] = "30"
        if origin := r.headers.get("origin"):  # without these the page sees a CORS error instead of the answer
            headers |= {"access-control-allow-origin": origin, "access-control-allow-credentials": "true"}
        route.fulfill(status=status, headers=headers, body=body)

    def _lose_answer(self, route: Route, r: Request, note: dict[str, Any]) -> None:
        """The application gets the request, through the proxy like every other one, and its answer goes nowhere."""
        try:
            got = route.fetch(max_redirects=0, timeout=FETCH_MS)
        except PlaywrightError as e:
            note["reached_application"] = False
            self.problem = EnvironmentFailure(f"{note['route']} did not answer the request whose answer should be lost: "
                                              f"{str(e).splitlines()[0][:150]}")
            route.abort("connectionreset")
            return
        if refused := self._refused(r.url, got.headers):
            note["reached_application"] = False
            self.problem = refused
        else:
            note["application_status"] = got.status
            # The status is the application's own, so a 5xx here still counts.
            self.s.requests.append({
                "method": r.method, "url": r.url, "route": note["route"], "status": got.status, "resource_type": r.resource_type,
                "page_url": self.s.page.url, "response": got, "request_content_type": r.headers.get("content-type"),
                "response_content_type": got.headers.get("content-type"), "duration_ms": None,
                "injected": "after_send", "reached_application": True})
        route.abort("connectionreset")

    def _refused(self, url: str, headers: dict[str, str]) -> WorkerError | None:
        if HEADER not in headers:
            return None
        p, proxy = urlsplit(url), self.s.ctx.proxy
        label = f"{p.hostname}:{p.port or (443 if p.scheme == 'https' else 80)}"
        if label in proxy.blocked:
            return PolicyBlocked(f"{label}: {proxy.blocked[label]}")
        return EnvironmentFailure("The application is not reachable") if label in proxy.unreachable else None


def by_application(entry: dict[str, Any]) -> bool:
    """Whether the application itself gave this answer."""
    return not entry.get("injected") or bool(entry.get("reached_application"))
