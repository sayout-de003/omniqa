"""Browser scenarios."""

import re
import time
from collections.abc import Callable

from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.enums import ExecutionResultStatus as Status
from omniqa_contracts.protocol import StepResult
from omniqa_contracts.scenario import (
    Assertion,
    Click,
    Download,
    Drag,
    Extract,
    Fill,
    FindRecord,
    GoBack,
    Hover,
    HttpRequest,
    Login,
    Navigate,
    Press,
    Reload,
    Select,
    SetChecked,
    Step,
    Target,
    Upload,
    WaitFor,
)
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from ..common import absolute, compare, route_of
from ..errors import EnvironmentFailure, InfrastructureError, PolicyBlocked, SignInNotAccepted, TestDefect
from ..http_client import Auth, is_login_route
from ..runtime import JobContext
from ..scenario_runner import ScenarioRunner, Verdict, regex_found, unsupported_check, unsupported_step
from .dom import FIELD_INVALID, SIGNED_IN
from .downloads import SavedFile, save
from .focus import focus_shown
from .locate import candidates, describe, find, matches
from .login import PASSWORD, dismiss_consent, login, storage_tokens
from .records import (
    Before,
    Found,
    before_submit,
    find_record,
    open_field,
    record_absent,
    record_found,
    submitted,
)
from .records import look as look_for
from .session import BrowserSession, is_crash


class BrowserRunner(ScenarioRunner):
    def __init__(self, ctx: JobContext, s: BrowserSession):
        super().__init__(ctx)
        self.s = s
        self.before: tuple[str, int] = ("", 0)
        self.changed = False
        self.http_is_last = False
        self.other_roles: dict[str, Auth] = {}
        self.signed_in_seen = False  # a page opened after signing in showed that the session works
        self.sent = Before()  # state before the last click or key press
        self.record: Found | None = None
        self.file: SavedFile | None = None
        self._file_of: object = None  # the download that `file` was saved from
        self.result.environment |= {"browser": s.browser_name, "browser_version": s.browser.version,
                                    "viewport": f"{s.viewport[0]}x{s.viewport[1]}"}

    def current_url(self) -> str | None:
        return self.s.page.url

    # ---- actions
    def perform(self, a) -> None:
        self.before = self.s.mark()
        self.http_is_last = False
        try:
            self._act(a)
            self.s.follow_popup()
        except PlaywrightTimeout as e:
            # The control exists but is covered, disabled or moving. That alone does not prove a defect.
            raise TestDefect(f"The action did not complete in time: {str(e).splitlines()[0][:200]}") from None
        except PlaywrightError as e:
            if is_crash(e):
                raise InfrastructureError("The browser crashed") from None
            raise TestDefect(f"The action is not possible: {str(e).splitlines()[0][:300]}") from None

    def _act(self, a) -> None:
        s, page = self.s, self.s.page
        if isinstance(a, Navigate):
            s.goto(a.url)
            dismiss_consent(s)
            self._still_signed_in(a.url)
            return
        if isinstance(a, Click | Press):
            self.sent = before_submit(s)
        if isinstance(a, FindRecord):
            self.record = find_record(s, a, self.sent.url, self.record)
            return
        if isinstance(a, Click):
            target = find(page, a.target)
            if a.double:
                target.dblclick(button=a.button)
            elif a.count == 1:
                target.click(button=a.button)
            else:
                self._rapid_clicks(target, a.count, a.button)
        elif isinstance(a, Drag):
            source, to = find(page, a.target), find(page, a.to)
            source.drag_to(to)
        elif isinstance(a, Download):
            self._download(a)
        elif isinstance(a, Fill):
            find(page, a.target).fill(a.value)
            return
        elif isinstance(a, Select):
            box = find(page, a.target)
            try:
                box.select_option(value=a.value, timeout=2000)
            except PlaywrightTimeout:
                box.select_option(label=a.value)
        elif isinstance(a, SetChecked):
            box = find(page, a.target, hidden_ok=True)
            box.set_checked(a.checked, force=not box.is_visible())
        elif isinstance(a, Press):
            find(page, a.target).press(a.key) if a.target else page.keyboard.press(a.key)
        elif isinstance(a, Upload):
            find(page, a.target, hidden_ok=True).set_input_files(
                {"name": a.filename, "mimeType": a.mime_type, "buffer": a.content.encode()})
        elif isinstance(a, Hover):
            find(page, a.target).hover()
        elif isinstance(a, GoBack):
            page.go_back(wait_until="domcontentloaded")
        elif isinstance(a, Reload):
            page.reload(wait_until="domcontentloaded")
        elif isinstance(a, WaitFor):
            if a.target:
                find(page, a.target, timeout=(a.milliseconds or 10000) / 1000)
            else:
                page.wait_for_timeout(a.milliseconds or 500)
        elif isinstance(a, Login):
            self._login(a.role)
            return
        elif isinstance(a, HttpRequest):
            self._http(a)
            return
        elif isinstance(a, Extract):
            text = find(page, Target(css=a.expression or "body")).inner_text().strip() if a.source == "text" else None
            self.extract(a, text)
            return
        else:
            raise unsupported_step(a.action, "browser")
        s.settle()

    def _still_signed_in(self, wanted: str) -> None:
        """A login page right after signing in means that the sign-in was not accepted. It is a result only when the step
        expects to be refused, or when an earlier page of this scenario showed that the session works."""
        s, wanted = self.s, absolute(self.s.base_url, wanted)
        if self.role is None or is_login_route(wanted):
            return
        here = s.page.url
        asked = route_of(here) != route_of(wanted) and (
            is_login_route(here) or s.page.locator(PASSWORD).locator("visible=true").count() == 1)
        if not asked:
            self.signed_in_seen = self.signed_in_seen or s.page.evaluate(SIGNED_IN, self.values.account.username)
            return
        refusal = any(a.kind in ("element_absent", "text_absent") or (
            a.kind == "url_matches" and regex_found(str(a.value), here)) for a in self.step.assertions)
        if not refusal and not self.signed_in_seen:
            raise SignInNotAccepted(f"The application asked {self.role} to sign in again at {route_of(wanted)}")

    def _download(self, a: Download) -> None:
        s, known = self.s, len(self.s.downloads)
        find(s.page, a.target).click()
        end = time.monotonic() + 15
        while len(s.downloads) == known:
            if s.guard.exceeded:
                raise PolicyBlocked("The downloaded files are larger than the limit")
            if time.monotonic() >= end:
                raise TestDefect(f"No download started after using {describe(a.target)}")
            s.page.wait_for_timeout(100)
        self._save_file()

    def _save_file(self) -> None:
        """Keeps the newest download, once."""
        newest = self.s.downloads[-1] if self.s.downloads else None
        if newest is not None and newest is not self._file_of:
            self.file = save(self.ctx, newest, self.s.guard, self.s.in_scope, self.execution_id)
            self._file_of = newest

    def _rapid_clicks(self, target, count: int, button: str = "left") -> None:
        """Real mouse clicks at a fast human pace, until the page that holds the control is gone."""
        target.scroll_into_view_if_needed()
        box, page, url = target.bounding_box(), self.s.page, self.s.page.url
        if box is None:
            raise TestDefect("The control disappeared before it could be clicked")
        for _ in range(count):
            if page.is_closed() or page.url != url:
                break
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, button=button)
            page.wait_for_timeout(40)

    def prepare(self) -> None:
        """A role signs in first, unless the scenario does that itself or tests the login form. Signing out later
        on does not count: that scenario still starts signed in."""
        spec = self.spec
        own = isinstance(spec.steps[0].do, Login) or any(isinstance(x.do, Login) and x.do.role for x in spec.steps)
        types_account = "{{account." in spec.model_dump_json().replace("{{ ", "{{")
        if spec.user_role and not types_account and not own:
            self._login(spec.user_role)

    def _login(self, role: str | None) -> None:
        self.s.new_context()
        self.role, self.signed_in_seen = role, False
        if role is None:
            return
        account = self.ctx.account(role)
        if account is None:
            raise EnvironmentFailure(f"No test account is stored for the role {role}")
        self.values.account = account
        login(self.s, account)

    def _http(self, a: HttpRequest) -> None:
        """Sent outside the page, with its cookies, so that the browser does not alter the request."""
        url = a.url if a.url.startswith("http") else self.s.base_url
        if a.auth_role and a.auth_role != self.role:
            other = a.auth_role
            self.responses = self.send_as(a, other, None if self.ctx.account(other) and self.ctx.account(other).api_login_url
                                          else lambda: self._auth_of(other))
        else:
            auth = Auth(storage_tokens(self.s) if self.role and self.s.page.url.startswith("http") else {},
                        {c["name"]: c["value"] for c in self.s.context.cookies(url)})
            sent = dict(auth.cookies)
            self.responses = self.send_as(a, self.role, lambda: auth) if self.role else self.http.send(a, auth)
            new = [{"name": k, "value": v, "url": url} for k, v in auth.cookies.items() if sent.get(k) != v]
            if new:
                self.s.context.add_cookies(new)
        self.http_is_last = True
        self.s.activity += 1

    def _auth_of(self, role: str) -> Auth:
        """Another role signs in with a separate profile, so that the scenario's own session is untouched."""
        if role not in self.other_roles:
            account = self.ctx.account(role)
            if account is None:
                raise EnvironmentFailure(f"No test account is stored for the role {role}")
            with BrowserSession.sibling(self.s) as other:
                login(other, account)
                self.other_roles[role] = Auth(storage_tokens(other), {
                    c["name"]: c["value"] for c in other.context.cookies(other.base_url)})
        return self.other_roles[role]

    # ---- checks
    def _poll(self, probe: Callable[[], bool], want: bool = True, seconds: float = 5) -> bool:
        end = time.monotonic() + seconds
        while True:
            try:
                if probe() == want:
                    return want
            except PlaywrightError as e:
                if is_crash(e):
                    raise InfrastructureError("The browser crashed") from None
                if time.monotonic() >= end:
                    raise TestDefect(f"The page could not be read: {str(e).splitlines()[0][:200]}") from None
            if time.monotonic() >= end:
                return not want
            self.s.page.wait_for_timeout(120)

    def check(self, a: Assertion) -> Verdict:
        try:
            verdict = self._check(a)
            self.signed_in_seen |= bool(verdict[0]) and a.kind == "element_visible" and self.role is not None
            return verdict
        except PlaywrightError as e:
            if is_crash(e):
                raise InfrastructureError("The browser crashed") from None
            raise TestDefect(str(e).splitlines()[0][:300]) from None

    def _check(self, a: Assertion) -> Verdict:
        s, page, kind = self.s, self.s.page, a.kind
        if kind in ("http_status", "header_present", "response_time_ms") and not self.http_is_last:
            held, self.responses = self.responses, [s.document] if s.document else []
            verdict = self.check_http(a)
            self.responses = held
            return verdict
        if (verdict := self.check_http(a)) is not None:
            return verdict
        if kind in ("url_matches", "url_not_matches"):
            want = kind == "url_matches"
            ok = self._poll(lambda: regex_found(str(a.value), page.url), want, 5 if want else 1) == want
            return ok, f"URL {'matches' if want else 'does not match'} {a.value}", page.url
        if kind in ("text_visible", "text_absent"):
            want, needle = kind == "text_visible", _flat(str(a.value))
            ok = self._poll(lambda: needle in _flat(page.evaluate("() => document.body ? document.body.innerText : ''")),
                            want) == want
            return ok, f"page {'shows' if want else 'does not show'} {a.value!r}", _shown_or_not(want if ok else not want)
        if kind in ("element_visible", "element_absent"):
            want = kind == "element_visible"
            ok = self._poll(lambda: matches(page, self._target(a)) is not None, want) == want
            return ok, f"{describe(a.target)} is {'visible' if want else 'not visible'}", _shown_or_not(want if ok else not want)
        if kind == "element_enabled":
            enabled = self._poll(find(page, self._target(a)).is_enabled)
            return enabled, f"{describe(a.target)} is enabled", "enabled" if enabled else "disabled"
        if kind == "element_count":
            count = 0

            def probe() -> bool:
                nonlocal count
                count = next((n for c in candidates(page, self._target(a)) if (n := c.locator("visible=true").count())), 0)
                return compare(a.op, count, a.number)

            return self._poll(probe), f"number of {describe(a.target)} {a.op} {a.number:g}", str(count)
        if kind == "field_invalid":
            field = find(page, self._target(a), hidden_ok=True)
            reason: list[str] = []
            ok = self._poll(lambda: bool((r := field.evaluate(FIELD_INVALID)) and not reason.append(r)), seconds=3)
            return ok, f"{describe(a.target)} is marked invalid", reason[0] if reason else "accepted without an error"
        if kind == "state_changed":
            ok = s.changed_since(self.before)
            return ok, "the page reacts", "it changed" if ok else "nothing changed and no request was sent"
        if kind == "no_server_error":
            s.settle(3)
            bad = [x for x in s.requests if x["status"] >= 500] + self.server_errors()
            return not bad, "no 5xx response", f"{bad[0]['method']} {bad[0]['route']} -> {bad[0]['status']}" if bad else "none"
        if kind == "no_console_error":
            if not s.exceptions:
                return True, "no uncaught JavaScript error", "none"
            if s.exceptions[0]["blocked_scripts"]:
                return None, "no uncaught JavaScript error", "scripts from hosts outside the allowed list were not loaded"
            return False, "no uncaught JavaScript error", s.exceptions[0]["message"]
        if kind == "focus_visible":
            shown, actual = focus_shown(page)
            return shown, "the focused element is visible and shows its focus", actual
        if kind == "file_downloaded":
            return self._check_file(a)
        if kind == "submit_accepted":
            return self._check_submit(a)
        if kind == "field_value":
            want = _flat(str(a.value))
            ok = self._poll(lambda: _flat(open_field(s, self._target(a))) == want)
            return ok, f"{describe(a.target)} holds {a.value!r}", "it does" if ok else f"{open_field(s, a.target)[:200]!r}"
        if kind.startswith("record_"):
            return self._check_record(a)
        raise unsupported_check(kind, "browser")

    def _check_submit(self, a: Assertion) -> Verdict:
        end = time.monotonic() + 4
        while True:  # a message may take a moment, and a page may be on its way
            verdict = submitted(self.s, self._target(a), self.sent)
            if verdict[0] is not None or time.monotonic() >= end:
                return verdict
            self.s.page.wait_for_timeout(200)

    def _check_record(self, a: Assertion) -> Verdict:
        r = self.record
        if r is None:
            raise TestDefect(f"{a.kind} needs a find_record step before it")
        if a.kind == "record_found":
            return record_found(r)
        if a.kind == "record_absent":
            return record_absent(r)
        if a.kind == "record_count":
            want = f"number of such records {a.op} {a.number:g}"
            if r.where not in ("list", "search"):
                return None, want, "the record was not found in the list"
            return compare(a.op, r.count, a.number), want, str(r.count)
        want = f"the record shows {a.value!r}"
        if not r.where:
            return None, want, record_found(r)[2]

        def shown() -> bool:
            seen = look_for(self.s, str(a.value))
            return seen["page"] or seen["field"]

        ok = self._poll(shown)
        return ok, want, "it does" if ok else f"{look_for(self.s, r.text)['around'] or 'nothing'!r}"

    def _check_file(self, a: Assertion) -> Verdict:
        if self.file is None:
            self._poll(lambda: bool(self.s.downloads))
        self._save_file()
        want = "a file is downloaded" + (f", named like {a.value}" if a.value else "")
        if a.number is not None:
            want += f", with a size {a.op} {a.number:g} bytes"
        f = self.file
        if f is None:
            return False, want, "no file was downloaded"
        if f.error:
            return False, want, f"{f.name} was offered but did not arrive: {f.error}"
        ok = (not a.value or regex_found(str(a.value), f.name)) and (a.number is None or compare(a.op, f.size, a.number))
        return ok, want, f"{f.name}, {f.size} bytes"

    @staticmethod
    def _target(a: Assertion):
        if a.target is None:
            raise TestDefect(f"{a.kind} needs a target")
        return a.target

    # ---- evidence
    def after_step(self, index: int, step: Step, result: StepResult) -> None:
        failed = result.status in (Status.FAILED, Status.BLOCKED)
        last = index == len(self.spec.steps) - 1
        if (failed or step.assertions or last) and self.s.page.url != "about:blank":
            result.screenshot_evidence_id = self.s.screenshot(step.title, self.execution_id, step_index=index)
        if failed:
            try:
                html = self.s.page.evaluate(_SNAPSHOT)
                self.ctx.upload(EvidenceType.DOM_SNAPSHOT, html[:2_000_000], "text/plain", f"DOM at: {step.title}",
                                self.execution_id, {"url": self.s.page.url, "step_index": index})
            except PlaywrightError as e:
                if is_crash(e):
                    raise InfrastructureError("The browser crashed") from None

    def finish(self) -> None:
        r, s = self.result, self.s
        r.failed_requests = [{"method": x["method"], "url": x["url"], "route": x["route"], "status": x["status"],
                              "body": s.response_body(x)} for x in s.requests if x["status"] >= 500][:20]
        r.failed_requests += [{k: x[k] for k in ("method", "url", "route", "status", "body")} for x in self.server_errors()]
        r.requests = [{"method": x["method"], "route": x["route"], "status": x["status"]}
                      for x in [*s.requests, *self.http.log] if x.get("resource_type", "") not in _ASSETS][:300]
        # The message is the first line: findings are grouped by it. The stack leads to the source.
        r.console_errors = [x["message"].splitlines()[0] + ("\n" + x["stack"] if x["stack"] else "") for x in s.exceptions][:50]
        self.upload_network_log([{k: v for k, v in x.items() if k not in ("response", "body")}
                                 for x in [*s.requests, *self.http.log]])
        if s.console_errors or s.exceptions:
            self.ctx.upload_json(EvidenceType.CONSOLE_LOG, {"exceptions": s.exceptions, "errors": s.console_errors[:200]},
                                 "Browser console", scenario_execution_id=self.execution_id)
        s.finish_recordings(self.execution_id, keep_trace=r.status in (Status.FAILED, Status.BLOCKED))


_ASSETS = {"image", "stylesheet", "font", "media", "script", "manifest"}
# Form values are left out: outerHTML holds attributes only, and password attributes are blanked.
_SNAPSHOT = r"""() => { const c = document.documentElement.cloneNode(true);
  c.querySelectorAll('input[type=password],input[type=hidden]').forEach(e => e.removeAttribute('value'));
  c.querySelectorAll('script,style').forEach(e => { e.textContent = ''; }); return c.outerHTML; }"""


def _flat(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def _shown_or_not(shown: bool) -> str:
    return "shown" if shown else "not shown"


def execute_scenario(ctx: JobContext) -> dict:
    session = BrowserSession(ctx, ctx.input.base_url, video=ctx.input.record_video, trace=True)
    session.keep_downloads = True
    with session as s:
        return BrowserRunner(ctx, s).run().model_dump(mode="json")

