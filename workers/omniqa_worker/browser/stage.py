"""The browser of a job as a stage: Chromium's own screencast out, a person's clicks and keys in.

What a person does goes through the same browser context, so the filtering proxy, the allowed hosts and Observe mode bind
them just as they bind OmniQA. Firefox and WebKit have no screencast; they send single pictures.
"""

import re
import time
from typing import TYPE_CHECKING

from omniqa_contracts.protocol import LiveInput
from playwright.sync_api import Error as PlaywrightError

from ..errors import WorkerError

if TYPE_CHECKING:
    from .session import BrowserSession

STILL_SECONDS = 1.0
FIRST_SECONDS = 0.5  # a screencast that has sent nothing by then gets a single picture to begin with
KEY = re.compile(r"((Control|Alt|Shift|Meta|ControlOrMeta)\+){0,3}([A-Za-z0-9]|[!-/:-@\[-`{-~]|[A-Z][A-Za-z]{1,14}|F\d{1,2})")

# Text that only the test account's owner may read shows as dots, also in fields that are not password fields. Without a
# new element, because tests compare the document. Chromium draws this itself, whatever the page's security policy says.
CONCEAL = """(() => { try {
  const sheet = new CSSStyleSheet();
  sheet.replaceSync(%r + "{-webkit-text-security: disc !important}");
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
} catch {} })()"""


class BrowserStage:
    def __init__(self, session: "BrowserSession"):
        self.s = session
        self._cdp = None
        self._page = None
        self._still = 0.0
        self._started = 0.0  # 0 = a picture has arrived

    # ---- pictures
    def refresh(self, watched: bool) -> None:
        page = self.s.page
        if not watched or page.is_closed():
            self._stop()
        elif self.s.browser_name != "chromium":
            if time.monotonic() - self._still > STILL_SECONDS and (data := self.s.capture()):
                self._still = time.monotonic()
                self.s.ctx.live.show(data, *self.s.viewport, mime_type="image/png", url=page.url)
        elif page is not self._page:
            self._stop()
            self._start(page)
        elif self._started and time.monotonic() - self._started > FIRST_SECONDS:
            self._started = 0.0
            if data := self.s.capture():
                self.s.ctx.live.show(data, *self.s.viewport, mime_type="image/png", url=page.url)

    def _start(self, page) -> None:
        self._page, self._started = page, time.monotonic()
        try:
            self._cdp = page.context.new_cdp_session(page)
            self._cdp.on("Page.screencastFrame", self._on_frame)
            self._cdp.send("Page.startScreencast", {"format": "jpeg", "quality": 60, "maxWidth": 1280, "maxHeight": 1280})  # every frame: a still page has only one
        except PlaywrightError:
            self._cdp = None  # the page is going away; the next page gets its own session

    def _on_frame(self, e: dict) -> None:
        self._started = 0.0
        width, height = self.s.viewport
        self.s.ctx.live.show(e["data"], width, height, url=self._page.url)
        try:
            self._cdp.send("Page.screencastFrameAck", {"sessionId": e["sessionId"]})
        except (PlaywrightError, AttributeError):
            pass

    def _stop(self) -> None:
        cdp, self._cdp, self._page = self._cdp, None, None
        if cdp:
            try:
                cdp.send("Page.stopScreencast")
                cdp.detach()
            except PlaywrightError:
                pass

    # ---- a person in control
    def act(self, inputs: list[LiveInput]) -> None:
        for i in inputs:
            try:
                self._apply(i)
            except (PlaywrightError, WorkerError) as e:  # as when a person clicks and nothing happens
                self.s.ctx.event("live.refused", str(e).splitlines()[0][:200])
        try:
            self.s.page.wait_for_timeout(60)
            self.s.follow_popup()
        except PlaywrightError:
            time.sleep(0.1)

    def _apply(self, i: LiveInput) -> None:
        page = self.s.page
        width, height = self.s.viewport
        x, y = i.x * width, i.y * height
        match i.kind:
            case "click":
                page.mouse.click(x, y, button=i.button, click_count=i.count)
            case "move":
                page.mouse.move(x, y)
            case "wheel":
                page.mouse.move(x, y)
                page.mouse.wheel(i.dx, i.dy)
            case "text":
                page.keyboard.insert_text(i.text)
            case "key":
                if KEY.fullmatch(i.text):
                    page.keyboard.press(i.text)
            case "back":
                page.go_back(wait_until="commit")
            case "reload":
                page.reload(wait_until="commit")
            case "goto":
                self.s.goto(i.text)
