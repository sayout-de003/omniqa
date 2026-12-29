"""Client of the Node desktop driver in workers/desktop. One JSON line per request and reply."""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

MAIN = Path(__file__).resolve().parents[2] / "desktop" / "main.js"
# The driver needs the desktop session, not the worker's tokens and settings. In the OmniQA app Electron serves as Node.js.
# The driver itself passes less than this to the apps it starts.
_PASSED = re.compile(r"^(PATH|HOME|USER|LOGNAME|LANG|LC_\w+|TZ|SHELL|TMPDIR|TEMP|TMP|DISPLAY|WAYLAND_DISPLAY|XAUTHORITY|"
                     r"DBUS_SESSION_BUS_ADDRESS|XDG_\w+|SYSTEMROOT|WINDIR|SYSTEMDRIVE|USERPROFILE|USERNAME|APPDATA|"
                     r"LOCALAPPDATA|PROGRAMDATA|PROGRAMFILES.*|COMSPEC|PATHEXT|ELECTRON_RUN_AS_NODE)$", re.I)


class DriverError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def default_command() -> list[str]:
    node = os.environ.get("OMNIQA_NODE") or shutil.which("node")
    main = Path(os.environ.get("OMNIQA_DESKTOP_DRIVER", MAIN))
    if not node or not main.exists():
        raise DriverError("permission", "Desktop testing needs Node.js 20 or later and the driver in workers/desktop.")
    return [node, str(main)]


class DesktopDriver:
    """`tick` runs several times a second while a request is open. If it raises, the driver is told to stop
    before the exception goes on, so a cancelled job does not finish the action it is in."""

    def __init__(self, command: list[str] | None = None, tick: Callable[[], None] = lambda: None):
        env = {k: v for k, v in os.environ.items() if _PASSED.match(k)}
        self._process = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            command or default_command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, text=True, encoding="utf-8")
        self._replies: queue.Queue[dict | None] = queue.Queue()
        self._errors = ""
        self._next = 0
        self._tick = tick
        self._write = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()
        self._error_reader = threading.Thread(target=self._read_errors, daemon=True)
        self._error_reader.start()

    def _read(self) -> None:
        for line in self._process.stdout:
            try:
                self._replies.put(json.loads(line))
            except ValueError:
                continue
        self._replies.put(None)

    def _read_errors(self) -> None:
        for line in self._process.stderr:
            self._errors = (self._errors + line)[-1000:]

    def _send(self, op: str, params: dict[str, Any]) -> int:
        with self._write:
            self._next += 1
            try:
                self._process.stdin.write(json.dumps({"id": self._next, "op": op, **params}) + "\n")
                self._process.stdin.flush()
            except (OSError, ValueError):
                raise DriverError("helper_failed", self._gone()) from None
            return self._next

    def _gone(self) -> str:
        self._error_reader.join(1)  # the reason can arrive just after the output closed
        return ("The desktop driver ended. " + self._errors.strip().rsplit("\n", 1)[-1]).strip()

    def call(self, op: str, timeout: float = 60, **params: Any) -> dict:
        wanted = self._send(op, params)
        until = time.monotonic() + timeout
        while True:
            try:
                self._tick()
            except BaseException:
                self.stop()
                raise
            try:
                reply = self._replies.get(timeout=0.25)
            except queue.Empty:
                if time.monotonic() > until:
                    self.stop()
                    raise DriverError("helper_failed", "The desktop driver did not answer in time.") from None
                continue
            if reply is None:
                self._replies.put(None)
                raise DriverError("helper_failed", self._gone())
            if reply.get("id") != wanted:  # the answer to a request that was given up, or to `stop`
                continue
            if reply["ok"]:
                return reply["result"]
            raise DriverError(reply["error"]["code"], reply["error"]["message"])

    def stop(self) -> None:
        """Emergency stop. The driver sends no input after it has read this."""
        try:
            self._send("stop", {"reason": "The job was stopped."})
        except DriverError:
            pass  # It has ended, so it sends nothing any more.

    def close(self) -> None:
        """Ends the driver and the apps it started."""
        self._tick = lambda: None
        try:
            self.call("quit", timeout=10)
        except DriverError:
            pass
        try:
            self._process.stdin.close()  # also makes the driver end its apps
            self._process.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            self._process.kill()
            self._process.wait()
