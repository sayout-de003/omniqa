"""Starts Appium 2 and speaks the W3C WebDriver protocol with it. Nothing here knows about scenarios."""

import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotYet
from pathlib import Path
from typing import Any

import httpx

from ..desktop.driver import DriverError

HOME = Path(os.environ.get("OMNIQA_MOBILE_HOME") or Path(__file__).resolve().parents[2] / "mobile")
START_SECONDS = 60
# Appium needs the SDKs, not the worker's tokens and settings.
_PASSED = re.compile(r"^(PATH|HOME|USER|LOGNAME|LANG|LC_\w+|TZ|SHELL|TMPDIR|TEMP|TMP|ANDROID_\w+|JAVA_HOME|DEVELOPER_DIR|"
                     r"XDG_\w+|SYSTEMROOT|WINDIR|SYSTEMDRIVE|USERPROFILE|USERNAME|APPDATA|LOCALAPPDATA|PROGRAMDATA|"
                     r"PROGRAMFILES.*|COMSPEC|PATHEXT|ELECTRON_RUN_AS_NODE)$", re.I)
_CODES = {"no such element": "not_found", "stale element reference": "stale", "invalid element state": "obscured",
          "element not interactable": "obscured", "unknown command": "unsupported", "unknown method": "unsupported",
          "unsupported operation": "unsupported", "invalid argument": "unsupported"}


def environment() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if _PASSED.match(k)}


def _command() -> tuple[list[str], dict[str, str]]:
    if own := os.environ.get("OMNIQA_APPIUM"):
        return [own], {}
    node = os.environ.get("OMNIQA_NODE") or shutil.which("node")
    main = HOME / "node_modules" / "appium" / "index.js"
    if not node or not main.exists():
        raise DriverError("permission", "Mobile testing needs Node.js 20 or later and Appium. "
                          "Run `npm install` in workers/mobile on this computer.")
    return [node, str(main)], {"APPIUM_HOME": str(HOME)}


class AppiumServer:
    """One server per job, on the loopback address. Its path is random, so that a web page or another program on this
    computer that finds the port still cannot use it."""

    def __init__(self, log_file: Path, driver: str, tick: Callable[[], None], command: list[str] | None = None):
        argv, extra = (command, {}) if command else _command()
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        path = f"/{secrets.token_hex(12)}"
        self.url = f"http://127.0.0.1:{port}{path}"
        self._log = log_file
        with log_file.open("wb") as out:
            self._process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
                [*argv, "--address", "127.0.0.1", "--port", str(port), "--base-path", path, "--use-drivers", driver,
                 "--log-level", "error", "--log-no-colors"],
                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, env=environment() | extra,
                cwd=log_file.parent, start_new_session=True)
        try:
            self._wait(tick)
        except BaseException:
            self.stop()
            raise

    def _wait(self, tick: Callable[[], None]) -> None:
        until = time.monotonic() + START_SECONDS
        with httpx.Client(trust_env=False, timeout=2) as http:
            while time.monotonic() < until:
                tick()
                if self._process.poll() is not None:
                    raise DriverError("helper_failed", f"Appium did not start. {self.last_words()}".strip())
                try:
                    value = http.get(f"{self.url}/status").json()["value"]
                except (httpx.HTTPError, ValueError, KeyError, TypeError):
                    time.sleep(0.3)
                    continue
                version = str((value.get("build") or {}).get("version", ""))
                if not version.startswith("2."):
                    raise DriverError("permission", f"Appium 2 is needed, but version {version or 'unknown'} is installed.")
                return
        raise DriverError("helper_failed", f"Appium did not start in {START_SECONDS} seconds.")

    def last_words(self) -> str:
        try:
            lines = self._log.read_text("utf-8", "replace").strip().splitlines()
        except OSError:
            return ""
        return " ".join(lines[-3:])[-500:]

    def stop(self) -> None:
        """Also ends what Appium started, such as `adb logcat`. It runs in its own process group."""
        for sign, wait in ((signal.SIGTERM, 10), (getattr(signal, "SIGKILL", signal.SIGTERM), 5)):
            try:
                if hasattr(os, "killpg"):
                    os.killpg(self._process.pid, sign)
                else:
                    self._process.terminate()
            except (ProcessLookupError, PermissionError):
                pass
            try:
                self._process.wait(wait)
            except subprocess.TimeoutExpired:
                pass


class WebDriver:
    """`tick` runs several times a second while a request is open, so that a cancelled job does not wait for it."""

    def __init__(self, url: str, tick: Callable[[], None], transport: httpx.BaseTransport | None = None):
        # The environment's proxy settings are for the outside world, not for this computer.
        self._http = httpx.Client(base_url=url, trust_env=False, transport=transport)
        self._pool = ThreadPoolExecutor(4, thread_name_prefix="webdriver")
        self._tick = tick
        self.session: str | None = None
        self.capabilities: dict[str, Any] = {}

    def start(self, capabilities: dict[str, Any], timeout: float) -> None:
        value = self._send("POST", "/session", {"capabilities": {"alwaysMatch": capabilities, "firstMatch": [{}]}}, timeout)
        self.session, self.capabilities = value["sessionId"], value.get("capabilities") or {}

    def call(self, method: str, path: str, body: dict | None = None, *, timeout: float = 60, secret: bool = False) -> Any:
        if not self.session:
            raise DriverError("helper_failed", "There is no device session.")
        return self._send(method, f"/session/{self.session}{path}", body, timeout, secret)

    def run(self, script: str, timeout: float = 60, /, **args: Any) -> Any:
        """One of the driver's own commands, for example `installApp`."""
        return self.call("POST", "/execute/sync", {"script": f"mobile: {script}", "args": [args]}, timeout=timeout)

    def _send(self, method: str, path: str, body: dict | None, timeout: float, secret: bool = False) -> Any:
        if body is None and method == "POST":
            body = {}
        headers = {"X-Appium-Is-Sensitive": "true"} if secret else {}
        reply: Future = self._pool.submit(self._http.request, method, path, json=body, headers=headers, timeout=timeout)
        while True:
            self._tick()
            try:
                response = reply.result(0.25)
                break
            except NotYet:
                continue
            except httpx.TimeoutException:
                raise DriverError("helper_failed", "The device did not answer in time.") from None
            except httpx.HTTPError:
                raise DriverError("helper_failed", "The connection to Appium was lost.") from None
        try:
            value = response.json()["value"]
        except (ValueError, KeyError, TypeError):
            raise DriverError("helper_failed", f"Appium gave an answer that cannot be read ({response.status_code}).") from None
        if response.status_code >= 400 or (isinstance(value, dict) and "stacktrace" in value and "error" in value):
            error = value if isinstance(value, dict) else {}
            text = (str(error.get("message") or "The device refused the command.").strip().splitlines() or [""])[0]
            raise DriverError(_CODES.get(str(error.get("error")), "helper_failed"), text[:400])
        return value

    def without_tick(self) -> None:
        """For cleaning up after a cancelled job."""
        self._tick = lambda: None

    def close(self) -> None:
        if self.session:
            try:
                self._send("DELETE", f"/session/{self.session}", None, 30)
            except DriverError:
                pass  # stopping the server ends the session too
            self.session = None
        self._pool.shutdown(wait=False, cancel_futures=True)
        self._http.close()
