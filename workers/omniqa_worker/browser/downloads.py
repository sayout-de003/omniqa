"""Files that the tested application offers. They come through the filtering proxy like all other traffic."""

import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path

from omniqa_contracts.enums import EvidenceType
from playwright.sync_api import Download
from playwright.sync_api import Error as PlaywrightError

from ..errors import PolicyBlocked
from ..proxy import FilteringProxy
from ..runtime import JobContext

MAX_BYTES = 25_000_000  # all downloads of one scenario together
MAX_SECONDS = 60


class SizeGuard:
    """Playwright gives no progress, so a thread watches the folder and cuts the connections once it is too large."""

    def __init__(self, folder: Path, proxy: FilteringProxy, limit: int = MAX_BYTES):
        self.folder, self.proxy, self.limit = folder, proxy, limit
        self.exceeded = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._watch, daemon=True, name="downloads")
        folder.mkdir(parents=True, exist_ok=True)
        self._thread.start()

    def size(self) -> int:
        total = 0
        for f in self.folder.rglob("*"):
            try:
                total += f.stat().st_size if f.is_file() else 0
            except OSError:  # renamed or removed in between
                pass
        return total

    def _watch(self) -> None:
        while not self._stop.wait(0.25):
            if self.size() > self.limit:
                self.exceeded = True
                self.proxy.cut_connections()
                return

    def close(self) -> None:
        self._stop.set()
        self._thread.join(2)


@dataclass
class SavedFile:
    name: str
    size: int = 0
    error: str | None = None  # the application offered the file, but it did not arrive


def save(ctx: JobContext, d: Download, guard: SizeGuard, url_ok, execution_id: str | None) -> SavedFile:
    name = Path(d.suggested_filename.replace("\\", "/")).name or "download"
    if d.url.startswith(("http:", "https:")) and not url_ok(d.url):
        d.cancel()
        raise PolicyBlocked("The file comes from outside the environment's allowed hosts")
    too_slow = threading.Event()

    def give_up() -> None:
        too_slow.set()
        ctx.proxy.cut_connections()

    timer = threading.Timer(max(1, min(MAX_SECONDS, ctx.remaining_seconds() - 5)), give_up)
    timer.daemon = True
    timer.start()
    refused = set(ctx.proxy.blocked)
    try:
        error = d.failure()  # waits for the end
        data = b"" if error else Path(d.path()).read_bytes()
    except (PlaywrightError, OSError) as e:
        error, data = str(e).splitlines()[0][:200], b""
    finally:
        timer.cancel()
    if guard.exceeded or len(data) > guard.limit:
        raise PolicyBlocked(f"The downloaded files are larger than the limit of {guard.limit // 1_000_000} MB")
    if too_slow.is_set():
        return SavedFile(name, error="it did not finish in time")
    if error:
        if set(ctx.proxy.blocked) - refused:
            raise PolicyBlocked("The file comes from outside the environment's allowed hosts")
        return SavedFile(name, error=error)
    try:
        content: bytes | str = data.decode("utf-8") if b"\0" not in data else data
    except UnicodeDecodeError:
        content = data
    # Text is redacted on upload, so the checksum of the original is kept beside it.
    ctx.upload(EvidenceType.DOWNLOAD, content, "text/plain" if isinstance(content, str) else "application/octet-stream",
               name, execution_id, {"filename": name, "size": len(data), "original_sha256": hashlib.sha256(data).hexdigest()})
    return SavedFile(name, len(data))
