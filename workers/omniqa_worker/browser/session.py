"""One browser for one job: contexts, signals from the page, and evidence."""

import re
import time
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import Autonomy, EvidenceType
from playwright.sync_api import (
    BrowserContext,
    Dialog,
    Download,
    Locator,
    Page,
    Request,
    Response,
    sync_playwright,
)
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from ..common import absolute, route_of
from ..errors import DeadlineExceeded, EnvironmentFailure, InfrastructureError, PolicyBlocked, TestDefect
from ..http_client import HttpResult
from ..proxy import HEADER
from ..runtime import JobContext
from .dom import EFFECTS, FINGERPRINT
from .downloads import SizeGuard
from .network import Traffic
from .stage import CONCEAL, BrowserStage

SENSITIVE = ("input[type=password], input[autocomplete$='-password' i], input[autocomplete='one-time-code'], "
             "input[name*='passw' i], input[id*='passw' i], input[name*='secret' i], input[name*='token' i]")
STATIC = {"image", "stylesheet", "font", "media", "script", "manifest", "other"}
_CRASHED = re.compile(r"Target (page, context or browser has been closed|crashed)|Browser (has been )?closed|Page crashed")


def is_crash(e: Exception) -> bool:
    return bool(_CRASHED.search(str(e)))


class BrowserSession:
    def __init__(self, ctx: JobContext, base_url: str, viewport: tuple[int, int] = (1280, 800), video: bool = False,
                 trace: bool = False, init_script: str | None = None, bypass_csp: bool = False):
        self.ctx, self.base_url = ctx, base_url
        self.viewport, self.video, self.trace = viewport, video, trace
        self.init_script, self.bypass_csp = init_script, bypass_csp
        self.requests: list[dict[str, Any]] = []
        self.exceptions: list[dict[str, Any]] = []
        self.console_errors: list[str] = []
        self.dialogs: list[str] = []
        self.accept_dialogs = True
        self.external_origins: set[str] = set()
        self.blocked_scripts = False  # a script from outside the allowed hosts could not load
        self.document: HttpResult | None = None
        self.activity = 0  # requests, popups, downloads: grows whenever an action has an effect outside the DOM
        self._pending: dict[Request, float] = {}
        self._read_only = False
        self.context: BrowserContext | None = None
        self._videos: list[Any] = []
        self._traces: list[Path] = []
        self._owner: BrowserSession | None = None
        self.browser_name: str = getattr(ctx.input, "browser", None) or ctx.config.browser
        self.keep_downloads = False  # only a scenario keeps files; exploration and audits cancel them
        self.downloads: list[Download] = []
        self.guard: SizeGuard | None = None
        self.name = "main"  # of the visitor, as in the step use_session
        self.phone = False
        self.device: dict[str, Any] = {}  # context options of the phone
        self.route_traffic = False  # only for scenarios that change the connection: routing turns the HTTP cache off
        self.block_service_workers = False  # their requests cannot be replaced
        self.traffic = Traffic(self)
        self.other_tabs: list[Page] = []  # where the visitor is in tabs that are not the current one
        self.old_pages: list[Page] = []  # open before this tab became the current one

    @classmethod
    def sibling(cls, other: "BrowserSession") -> "BrowserSession":
        """A separate profile in the same browser process."""
        s = cls(other.ctx, other.base_url, other.viewport)
        s._owner, s.browser = other, other.browser
        return s

    def visitor(self, name: str) -> "BrowserSession":
        """Someone else with the same kind of browser: own cookies, tabs, logs and downloads."""
        s = BrowserSession.sibling(self)
        s.name, s.video, s.trace = name, self.video, self.trace
        s.phone, s.device = self.phone, self.device
        s.route_traffic, s.block_service_workers = self.route_traffic, self.block_service_workers
        s.keep_downloads, s.guard = self.keep_downloads, self.guard
        s.traffic = Traffic(s, self.traffic.base)
        return s

    def __enter__(self) -> "BrowserSession":
        self._started = time.monotonic()
        if self._owner:
            self.new_context()
            return self
        self._pw = sync_playwright().start()
        try:
            chromium = self.browser_name == "chromium"
            args = ["--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--disable-background-networking"] if chromium else []
            # "<-loopback>" removes Chromium's built-in rule that localhost does not use the proxy.
            proxy = {"server": self.ctx.proxy_url} | ({"bypass": "<-loopback>"} if chromium else {})
            extra: dict[str, Any] = {"chromium_sandbox": self.ctx.config.chromium_sandbox} if chromium else {}
            if self.browser_name == "firefox":  # the same two rules for Firefox: loopback uses the proxy, no direct UDP
                extra["firefox_user_prefs"] = {"network.proxy.allow_hijacking_localhost": True,
                                               "media.peerconnection.enabled": False, "network.http.http3.enable": False}
            folder = self.ctx.workdir / "downloads"
            self.browser = getattr(self._pw, self.browser_name).launch(proxy=proxy, args=args, downloads_path=folder, **extra)
            if self.keep_downloads:
                self.guard = SizeGuard(folder, self.ctx.proxy)
            if self.phone:
                self._be_a_phone()
            self.new_context()
            self.ctx.live.stage = BrowserStage(self)
        except PlaywrightError as e:
            if self.guard:
                self.guard.close()
            self._pw.stop()
            if "Executable doesn't exist" in str(e):
                raise InfrastructureError(f"{self.browser_name.capitalize()} is not installed on this worker. "
                                          f"Run: playwright install --with-deps {self.browser_name}") from None
            raise InfrastructureError(f"The browser did not start: {str(e).splitlines()[0]}") from None
        return self

    def __exit__(self, kind: type | None, e: BaseException | None, tb: TracebackType | None) -> bool:
        if self._owner:
            self._close_context()
            return False
        self.ctx.live.stage = None
        try:
            self._close_context()
            self.browser.close()
        except PlaywrightError:
            pass
        finally:
            if self.guard:
                self.guard.close()
            self._pw.stop()
            self.ctx.meter("browser_seconds", time.monotonic() - self._started)
        if isinstance(e, PlaywrightError) and is_crash(e):
            raise InfrastructureError("The browser crashed") from None
        return False

    # ---- contexts
    def _be_a_phone(self) -> None:
        """Firefox can only take the size and the touch screen of a phone."""
        name = {"chromium": "Pixel 7", "webkit": "iPhone 14"}.get(self.browser_name)
        self.device = {k: v for k, v in (self._pw.devices[name] if name else {}).items() if k in ("user_agent", "is_mobile")}
        self.device |= {"has_touch": True} | ({"device_scale_factor": 2} if name else {})
        self.viewport = (390, 844)

    def new_context(self) -> Page:
        """A clean profile: no cookies or storage."""
        self._close_context()
        options: dict[str, Any] = {
            "viewport": {"width": self.viewport[0], "height": self.viewport[1]}, "accept_downloads": True,
            "ignore_https_errors": self.ctx.policy.network.allow_private, "bypass_csp": self.bypass_csp, **self.device,
        }
        if self.block_service_workers:
            options["service_workers"] = "block"
        if self.video:
            options["record_video_dir"] = str(self.ctx.workdir / "video")
        self.context = self.browser.new_context(**options)
        self.context.set_default_timeout(8000)
        self.context.set_default_navigation_timeout(25000)
        self.context.add_init_script(EFFECTS)
        if self.browser_name == "chromium":
            self.context.add_init_script(CONCEAL % SENSITIVE)
        if self.init_script:
            self.context.add_init_script(self.init_script)
        if self.browser_name != "chromium":
            # Firefox and WebKit have their own rules for when a proxy applies, so requests are also refused here.
            self.context.route(self._outside, lambda route: route.abort("blockedbyclient"))
        self.traffic.attach(self.context, self.route_traffic)
        if self.ctx.policy.autonomy == Autonomy.OBSERVE:  # the newest route decides first, so this stays the last one
            self.context.route("**/*", self._observe_only)
        self.context.on("request", self._on_request)
        self.context.on("response", self._on_response)
        self.context.on("requestfinished", lambda r: self._pending.pop(r, None))
        self.context.on("requestfailed", self._on_failed)
        self.context.on("page", self._on_page)
        if self.trace:
            self.context.tracing.start(screenshots=True, snapshots=True)
        self.page = self.context.new_page()
        self._pending.clear()
        self.downloads = []
        self.other_tabs, self.old_pages = [], []
        self._read_only = True
        return self.page

    def clear_profile(self) -> None:
        """Signs out without closing the other tabs, which keep showing what they showed."""
        self.context.clear_cookies()
        for page in self.context.pages:
            if not page.is_closed() and page.url.startswith(("http:", "https:")):
                try:
                    page.evaluate("() => { localStorage.clear(); sessionStorage.clear(); }")
                except PlaywrightError as e:
                    if is_crash(e):
                        raise
        self.document = None

    # ---- tabs of one visitor
    def open_tab(self) -> Page:
        self.page = self.context.new_page()
        self.document = None
        return self.page

    def show_tab(self, page: Page, others: list[Page]) -> None:
        """`others`: where the visitor is in the other tabs. A popup opened from now on belongs to this tab."""
        self.page, self.other_tabs = page, others
        self.old_pages = [p for p in self.context.pages if p is not page]
        if not page.is_closed():
            page.bring_to_front()

    def _close_context(self) -> None:
        if self.context is None:
            return
        if self.trace:
            path = self.ctx.workdir / f"trace-{self.name}-{len(self._traces)}.zip"
            self.context.tracing.stop(path=path)
            self._traces.append(path)
        if self.video:
            self._videos += [p.video for p in self.context.pages if p.video]
        self.context.close()
        self.context = None

    def writes_allowed(self):
        """Signing in sends a POST. It is the only write that Observe mode lets through."""
        session = self

        class _Allow:
            def __enter__(self):
                session._read_only = False

            def __exit__(self, *_):
                session._read_only = True

        return _Allow()

    def _observe_only(self, route) -> None:
        r = route.request
        query = r.method == "POST" and re.search(r'"query"\s*:\s*"\s*(query\b|\{)', r.post_data or "") is not None
        if self._read_only and r.method not in ("GET", "HEAD", "OPTIONS") and not query:
            self.ctx.event("policy.blocked", f"Observe mode stopped {r.method} {route_of(r.url)}")
            route.abort("blockedbyclient")
        else:
            route.fallback()

    def _outside(self, url: str) -> bool:
        return url.startswith(("http:", "https:", "ws:", "wss:")) and not self.in_scope(url)

    # ---- signals
    def in_scope(self, url: str) -> bool:
        return self.ctx.proxy.url_allowed(url)

    def _on_page(self, page: Page) -> None:
        self.activity += 1
        page.on("pageerror", self._on_exception)
        page.on("console", self._on_console)
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        page.on("filechooser", self._on_file_chooser)

    def _on_file_chooser(self, _chooser) -> None:
        self.activity += 1

    def _on_download(self, d) -> None:
        self.activity += 1
        self.ctx.event("download.started", d.suggested_filename)
        if self.keep_downloads and not self.guard.exceeded:
            self.downloads.append(d)
            return
        try:
            d.cancel()
        except PlaywrightError:
            pass

    def _on_dialog(self, d: Dialog) -> None:
        self.activity += 1
        self.dialogs.append(f"{d.type}: {d.message}"[:300])
        try:
            if d.type == "beforeunload" or self.accept_dialogs:
                d.accept(d.default_value or "QA") if d.type == "prompt" else d.accept()
            else:
                d.dismiss()
        except PlaywrightError:
            pass

    def _on_exception(self, e) -> None:
        text = f"{getattr(e, 'name', 'Error')}: {getattr(e, 'message', e)}"
        self.exceptions.append({"message": text[:1000], "stack": (getattr(e, "stack", "") or "")[:3000],
                                "blocked_scripts": self.blocked_scripts, "url": self.page.url,
                                "after_fault": self.traffic.tainted})
        self.ctx.event("console.error", text)

    def _on_console(self, m) -> None:
        if m.type == "error":
            self.console_errors.append(m.text[:1000])

    def _on_request(self, r: Request) -> None:
        if not r.url.startswith(("http:", "https:", "ws:", "wss:")):
            return
        if not self.in_scope(r.url):
            p = urlsplit(r.url)
            self.external_origins.add(f"{p.scheme}://{p.netloc}")
            self.blocked_scripts |= r.resource_type == "script"
            return
        self.activity += r.resource_type not in ("image", "font", "stylesheet", "media")
        self._pending[r] = time.monotonic()

    def _on_response(self, r: Response) -> None:
        q = r.request
        if not self.in_scope(q.url):
            return
        if q.url.startswith("http:") and HEADER in r.headers:
            return  # written by our proxy, not by the application
        started, waited = self._pending.get(q), self.traffic.delayed.pop(q, 0)
        injected = self.traffic.replaced.get(q)
        entry = {"method": q.method, "url": q.url, "route": route_of(q.url), "status": r.status,
                 "resource_type": q.resource_type, "page_url": self.page.url, "response": r,
                 "request_content_type": q.headers.get("content-type"),
                 "response_content_type": r.headers.get("content-type"),
                 "duration_ms": max(round((time.monotonic() - started) * 1000 - waited, 1), 0) if started else None}
        if injected:
            entry["injected"] = injected
        self.requests.append(entry)
        try:
            top = q.is_navigation_request() and q.frame == self.page.main_frame
        except PlaywrightError:  # a service worker request has no frame
            top = False
        if top and injected:
            self.document = None  # there is no answer of the application to check
        elif top and not 300 <= r.status < 400:
            self.traffic.document_loaded()
            self.document = HttpResult(q.method, q.url, r.status, r.headers, "", entry["duration_ms"] or 0)

    def _on_failed(self, r: Request) -> None:
        self._pending.pop(r, None)

    # ---- actions
    def _open(self, url: str) -> Any:
        """A navigation that began before, such as a form that a person just sent, can still arrive and cut off this one. It is let
        through first, and then the address is opened again."""
        for last in (False, False, True):
            try:
                return self.page.goto(url, wait_until="domcontentloaded")
            except PlaywrightError as e:
                if last or "is interrupted by another navigation" not in str(e):
                    raise
            try:
                self.page.wait_for_load_state("domcontentloaded", timeout=3000)
            except PlaywrightTimeout:
                pass

    def goto(self, url: str) -> None:
        url = absolute(self.base_url, url)
        if not self.in_scope(url):
            raise PolicyBlocked(f"{url} is outside the environment's allowed hosts")
        try:
            r = self._open(url)
        except PlaywrightTimeout:
            if why := self.traffic.explains(url):
                raise TestDefect(f"{route_of(url)} could not be opened, because {why}") from None
            raise EnvironmentFailure(f"{route_of(url)} did not load in time") from None
        except PlaywrightError as e:
            if is_crash(e):
                raise InfrastructureError("The browser crashed") from None
            if why := self.traffic.explains(url):
                raise TestDefect(f"{route_of(url)} could not be opened, because {why}") from None
            if "Download is starting" in str(e) or "ERR_ABORTED" in str(e):
                return  # a file, or a 204: the page stays where it was
            raise EnvironmentFailure(f"The application is not reachable: {str(e).splitlines()[0][:200]}") from None
        if r is not None and r.url.startswith("http:") and (kind := r.headers.get(HEADER)):
            if kind == "blocked":
                raise PolicyBlocked(f"{url} leads outside the environment's allowed hosts")
            raise EnvironmentFailure("The application is not reachable")
        self.settle()

    def settle(self, cap: float = 6) -> None:
        """Waits until documents and data requests have been quiet for a moment. Long polling does not hold it up."""
        if len(self.requests) > self.ctx.policy.network.max_requests:
            raise DeadlineExceeded("The request budget of this job is used up")
        try:
            self.page.wait_for_load_state("load", timeout=8000)
        except PlaywrightTimeout:
            pass
        end, quiet = time.monotonic() + cap, 0
        while time.monotonic() < end and quiet < 4:
            self.ctx.live.refresh()
            now = time.monotonic()
            busy = any(now - t < 4 and r.resource_type in ("document", "xhr", "fetch", "script")
                       for r, t in list(self._pending.items()))
            quiet = 0 if busy else quiet + 1
            self.page.wait_for_timeout(75)

    def fingerprint(self) -> str:
        for _ in range(3):
            try:
                return self.page.evaluate(FINGERPRINT)
            except PlaywrightError as e:
                if is_crash(e):
                    raise
                self.settle(2)  # it navigated while being read
        return self.page.url

    def changed_since(self, before: tuple[str, int], wait: float = 2.0) -> bool:
        end = time.monotonic() + wait
        while True:
            if self.activity != before[1] or self.fingerprint() != before[0]:
                return True
            if time.monotonic() >= end:
                return False
            self.page.wait_for_timeout(150)

    def mark(self) -> tuple[str, int]:
        return self.fingerprint(), self.activity

    def follow_popup(self) -> None:
        """Continue in the newest tab, as a person would."""
        pages = [p for p in self.context.pages if not p.is_closed() and p not in self.old_pages]
        if pages and pages[-1] is not self.page and (self.in_scope(pages[-1].url) or pages[-1].url == "about:blank"):
            self.page = pages[-1]
            self.settle()
        elif self.page.is_closed():
            left = pages or [p for p in self.context.pages if not p.is_closed() and p not in self.other_tabs]
            self.page = left[-1] if left else self.page

    # ---- evidence
    def response_body(self, entry: dict[str, Any], limit: int = 2000) -> str:
        try:
            return entry["response"].text()[:limit]
        except (PlaywrightError, UnicodeDecodeError):
            return ""

    def screenshot(self, label: str, execution_id: str | None = None, mask: list[str] = (), full_page: bool = False,
                   **extra: Any) -> str | None:
        data = self.capture(mask, full_page)
        if data is None:
            return None
        return self.ctx.upload(EvidenceType.SCREENSHOT, data, "image/png", label, execution_id,
                               {"url": self.page.url, "viewport": f"{self.viewport[0]}x{self.viewport[1]}", **extra})

    def capture(self, mask: list[str] = (), full_page: bool = False, element: Locator | None = None) -> bytes | None:
        common: dict[str, Any] = {"animations": "disabled", "caret": "hide", "timeout": 15000, "mask_color": "#777777",
                                  "mask": [self.page.locator(s) for s in [SENSITIVE, *mask]]}
        try:
            return element.screenshot(**common) if element else self.page.screenshot(full_page=full_page, **common)
        except PlaywrightError as e:
            if is_crash(e):
                raise
            self.ctx.event("log", f"No screenshot: {str(e).splitlines()[0]}")
            return None

    def finish_recordings(self, execution_id: str | None, keep_trace: bool) -> None:
        self._close_context()
        whose = "" if self.name == "main" else f" of {self.name}"
        for path in self._traces if keep_trace else []:
            self.ctx.upload(EvidenceType.TRACE, self.ctx.redactor.zip(path.read_bytes()), "application/zip",
                            f"Playwright trace{whose}", execution_id)
        for v in self._videos:
            data = Path(v.path()).read_bytes()
            self.ctx.meter("video_seconds", time.monotonic() - self._started)
            self.ctx.upload(EvidenceType.VIDEO, data, "video/webm", f"Recording{whose}", execution_id)
        self._videos, self._traces = [], []
