"""desktop.discover: finds the windows of a desktop app and how to reach them, the way mobile.discover does for phones.

The app is a person's own, with their own data on their own computer. So more is left alone than on a test phone: also
whatever saves, opens, prints or installs, and the buttons of the window frame.
"""

import base64
import re
import time

from omniqa_contracts.enums import EvidenceType

from ..errors import EnvironmentFailure, InfrastructureError, PolicyBlocked
from ..mobile.explore import RISKY, Explorer
from ..mobile.screen import matches
from .driver import DesktopDriver, DriverError

ALSO_RISKY = re.compile(
    r"\b(save|replace|overwrite|open|import|export|print|upload|install|uninstall|update|upgrade|restart|empty|trash|move|"
    r"rename|sync|record|start|run|sign ?in|log ?in|format)\b", re.I)
FRAME = re.compile(r"(close|minimi[sz]e|maximi[sz]e|zoom|restore|(enter |exit )?full ?screen)( button| window)?", re.I)
TAPPED = {"button", "link", "listitem", "tab", "menuitem", "radio", "checkbox", "switch"}
GONE = {"app_crashed", "app_exited"}
WORDS = {"app_crashed": "The app crashed", "app_exited": "The app closed itself"}


class RiskyHere:
    @staticmethod
    def search(text: str) -> bool:
        return bool(RISKY.search(text) or ALSO_RISKY.search(text))


class DesktopDevice:
    """What `Explorer` needs of a phone, on top of the desktop driver. One driver lives as long as one start of the app."""

    def __init__(self, ctx, make_driver):
        self.ctx, self.make_driver = ctx, make_driver
        self.driver: DesktopDriver | None = None
        self.expected = "stopped"
        self._gone = ""

    def _call(self, op: str, **given) -> dict | None:
        """None when the app has ended. That is something to find out, not a fault of the test."""
        if self._gone or self.driver is None:
            return None
        try:
            return self.driver.call(op, **given)
        except DriverError as e:
            if e.code not in GONE:
                raise
            self._gone = "app_exited" if e.code == "app_exited" else f"app_crashed: {e}"
            return None

    def launch(self, app: str) -> None:
        self.terminate()
        self.driver, self.expected, self._gone = self.make_driver(tick=self.ctx.check_cancelled), "running", ""
        self.driver.call("init", allowed_apps=self.ctx.policy.allowed_apps)
        self._call("launch", timeout=60, app=app)

    def terminate(self) -> None:
        driver, self.driver, self.expected = self.driver, None, "stopped"
        if driver:
            driver.close()

    def snapshot(self) -> dict:
        found = self._call("snapshot")
        controls = [] if found is None else [
            {"value": "", "placeholder": "", "test_id": "", **c, "tapped": c["role"] in TAPPED, "secure": bool(c.get("secure")),
             "name": c.get("name") or "", "selected": c["role"] == "tab" and bool(c.get("checked")), "scrolls": False, "inside": None,
             "bounds": (c["x"], c["y"], c["width"], c["height"]), "seen": c}
            for c in found["controls"] if not (c["role"] == "button" and FRAME.fullmatch((c.get("name") or "").strip()))]
        return {"controls": controls, "truncated": bool(found and found["truncated"])}

    def place(self) -> str:
        return "Window"

    def click(self, control: dict) -> None:
        self._call("click", count=1, control=control["seen"])

    def screenshot(self) -> bytes:
        found = self._call("capture")
        if found is None:
            raise DriverError("no_window", "The app has ended.")
        png = base64.b64decode(found["png"])
        self.ctx.live.show(png, 0, 0, mime_type="image/png")
        return png

    def crash(self) -> str | None:
        if not self._gone and self.driver:
            app = next((a for a in self.driver.call("status")["apps"] if a["crashed"]), None)
            if app:
                self._gone = f"app_crashed: {app.get('signal') or 'exit code ' + str(app.get('exit_code'))}\n{app['stderr'][-3000:]}"
        # An app that ends without an error can be right to do so, for example after its last window was closed.
        return self._gone.replace("app_crashed", WORDS["app_crashed"], 1) if self._gone.startswith("app_crashed") else None

    def after_crash(self) -> None:
        self.terminate()


class DesktopExplorer(Explorer):
    family, verb, risky = "desktop", "Click", RiskyHere

    def tap(self, target) -> bool:
        found = matches(self.device.snapshot()["controls"], target)
        if len(found) != 1:
            return False
        self.device.click(found[0])
        self.bundle.coverage.actions_taken += 1
        return True


def discover(ctx, make_driver=DesktopDriver) -> dict:
    if ctx.input.app_id not in ctx.policy.allowed_apps:
        raise PolicyBlocked(f"{ctx.input.app_id} is not on the list of allowed apps.")
    started = time.monotonic()
    device = DesktopDevice(ctx, make_driver)
    try:
        explorer = DesktopExplorer(ctx, device)
        try:
            explorer.run()
        except DriverError as e:
            if not explorer.screens:
                raise
            explorer.bundle.coverage.stop_reason = str(e)  # what was found is still true
        bundle, cover = explorer.bundle, explorer.bundle.coverage
        cover.states_discovered = len(bundle.pages)
        cover.controls_discovered = sum(len(p.controls) for p in bundle.pages)
        cover.controls_explored = sum(c.explored for p in bundle.pages for c in p.controls)
        id_ = ctx.upload_json(EvidenceType.DISCOVERY_BUNDLE, bundle, "Desktop discovery")
    except DriverError as e:
        if e.code == "not_allowed":
            raise PolicyBlocked(str(e)) from None
        if e.code in ("permission", "helper_failed"):
            raise InfrastructureError(str(e)) from None
        raise EnvironmentFailure(str(e)) from None
    finally:
        device.terminate()
        ctx.usage["desktop_seconds"] = ctx.usage.get("desktop_seconds", 0) + time.monotonic() - started
    return {"bundle_evidence_id": id_, "coverage": cover.model_dump()}
