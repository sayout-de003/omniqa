"""Live pictures of a job, and a person taking over. The other end is backend/omniqa/modules/jobs/live.py.

Two threads share this. The handler's thread owns the browser: it makes pictures and applies inputs, through a `Stage`.
The sender's thread talks to the control plane, so a slow connection never slows a test down.
"""

import base64
import threading
from collections import deque
from collections.abc import Callable
from typing import Protocol

import httpx
from omniqa_contracts.protocol import LiveFrame, LiveInput, LiveReply

from .errors import InfrastructureError

FAST, SLOW, IDLE = 0.2, 1.0, 0.5  # seconds between two calls: with a new picture or a person in control, without, unwatched
MOST_BYTES = 2_000_000


class Stage(Protocol):
    """What can be watched and controlled. Only the handler's thread calls it."""

    def refresh(self, watched: bool) -> None:
        """Starts or stops the pictures, and follows the current page. Called often, so it must be cheap."""

    def act(self, inputs: list[LiveInput]) -> None:
        """Applies what a person did, then lets the page work for a moment."""


class Live:
    def __init__(self, send: Callable[[LiveFrame], LiveReply]):
        self._send = send
        self._lock = threading.Lock()
        self._frame: LiveFrame | None = None
        self._inputs: deque[LiveInput] = deque(maxlen=500)
        self._watched = threading.Event()
        self._held = threading.Event()
        self.stage: Stage | None = None
        self._busy = False
        self._again = False  # somebody new is looking, and a page that stands still sends nothing by itself

    @property
    def watched(self) -> bool:
        return self._watched.is_set()

    @property
    def held(self) -> bool:
        return self._held.is_set()

    def watch(self, wanted: bool) -> None:
        """From the heartbeat. The replies to pictures say when to stop."""
        if wanted and not self.watched:
            self._again = True
            self._watched.set()

    # ---- the handler's thread
    def show(self, data: bytes | str, width: int, height: int, *, mime_type: str = "image/jpeg", url: str = "") -> None:
        """The newest picture replaces one that was not sent yet. `data` as bytes or already in base64."""
        if not self.watched:
            return
        text = data if isinstance(data, str) else base64.b64encode(data).decode()
        if len(text) * 3 // 4 > MOST_BYTES:
            return
        frame = LiveFrame(mime_type=mime_type, data=text, width=width, height=height, url=url[:2000],
                          control=self.stage is not None)
        with self._lock:
            self._frame = frame

    def refresh(self) -> None:
        if self.stage and not self._busy:
            self._busy = True  # looking at the page can lead back here
            try:
                self._refresh()
            finally:
                self._busy = False

    def _refresh(self) -> None:
        if self._again:
            self._again = False
            self.stage.refresh(False)
        self.stage.refresh(self.watched)

    def act(self) -> bool:
        """While the job waits: applies what a person did and keeps the pictures coming. False when nobody is there, so
        the caller has to wait by itself."""
        if self.stage is None or self._busy or not (self.held or self.watched):
            return False
        with self._lock:
            inputs, self._inputs = list(self._inputs) if self.held else [], deque(maxlen=500)
        self._busy = True
        try:
            self._refresh()
            self.stage.act(inputs)
        finally:
            self._busy = False
        return True

    # ---- the sender's thread
    def run(self, done: threading.Event) -> None:
        """Until the job is done. What goes wrong here costs pictures, never the test."""
        pause, quiet = IDLE, 0.0
        while not done.wait(pause):
            if not self.watched:
                pause = IDLE
                continue
            with self._lock:
                frame, self._frame = self._frame, None
            pause = FAST
            if frame is None and not self.held:
                quiet += FAST
                if quiet < SLOW:
                    continue
            quiet = 0.0
            try:
                reply = self._send(frame or LiveFrame(control=self.stage is not None))
            except (InfrastructureError, httpx.HTTPError):
                self._held.clear()
                pause = 2.0
                continue
            except Exception:  # noqa: BLE001 - the lease was lost, or the server is older than this worker
                self._held.clear()
                self._watched.clear()
                return
            with self._lock:
                self._inputs.extend(reply.inputs if self.stage else [])
            self._held.set() if reply.held and self.stage else self._held.clear()
            if not reply.watch:
                self._watched.clear()
