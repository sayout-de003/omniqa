"""JSON client for the services a customer connects: GitLab, Bitbucket, Jira and Linear. It goes through the
SSRF-safe client, translates errors into our own, and never puts an address or a credential in a message."""

import time
from collections.abc import Callable
from typing import Any

import httpx

from ..core.errors import AppError, Conflict, Forbidden, Invalid, NotFound, RateLimited, Unavailable
from ..modules.notifications import safe_http


def _message(r: httpx.Response) -> str:
    """The formats differ: message (text, list or dict), error {message}, errorMessages, errors."""
    try:
        body = r.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""
    found: Any = body.get("message") or body.get("error_description") or body.get("error") or body.get("errorMessages") \
        or body.get("errors") or ""
    if isinstance(found, dict):
        found = found.get("message") or "; ".join(f"{k}: {v}" for k, v in found.items())
    if isinstance(found, list):
        found = "; ".join(str(x.get("message") or x) if isinstance(x, dict) else str(x) for x in found)
    return str(found)[:300]


class Rest:
    def __init__(self, label: str, code: str, base: str, headers: dict[str, str],
                 on_refused: Callable[[], None] | None = None):
        self.label, self.code, self.base, self.headers = label, code, base.rstrip("/"), headers
        self._on_refused = on_refused  # called when the service no longer accepts the credential

    def call(self, method: str, path: str, *, headers: dict[str, str] | None = None, retry: bool | None = None,
             **kw) -> httpx.Response:
        if path.startswith("https://"):
            if not path.startswith(self.base + "/"):  # the credential must not follow a link to another host
                raise Unavailable(f"{self.label} answered with an unexpected link.", code=f"{self.code}_unavailable")
            url = path
        else:
            url = self.base + path
        # Only reads are repeated: a lost reply to a write may have taken effect.
        attempts = 3 if (method == "GET" if retry is None else retry) else 1
        error = "no answer"
        for attempt in range(attempts):
            if attempt:
                time.sleep(attempt)
            try:
                r = safe_http.request(method, url, headers={"Accept": "application/json", "User-Agent": "omniqa"}
                                      | self.headers | (headers or {}), **kw)
            except safe_http.DeliveryBlocked as e:
                raise Invalid(f"{self.label} cannot be reached: {e}", code="address_not_allowed") from None
            except httpx.TransportError as e:
                error = type(e).__name__
                continue
            if r.status_code >= 500:
                error = str(r.status_code)
                continue
            if r.is_success:
                return r
            raise self._error(r)
        raise Unavailable(f"{self.label} did not answer ({error}). Try again.", code=f"{self.code}_unavailable")

    def json(self, method: str, path: str, **kw) -> Any:
        r = self.call(method, path, **kw)
        try:
            return r.json()
        except ValueError:  # a login page or proxy in front of the API
            raise Unavailable(f"{self.label} did not answer with JSON. Check its address.",
                              code=f"{self.code}_unavailable") from None

    def _error(self, r: httpx.Response) -> AppError:
        text = _message(r)
        detail = f": {text}" if text else "."
        if r.status_code == 401:
            if self._on_refused:
                self._on_refused()
            return Forbidden(f"{self.label} no longer accepts the credential. Connect it again.", code=f"{self.code}_refused")
        if r.status_code == 429:
            return RateLimited(f"{self.label}'s rate limit was reached. Try again later.", code=f"{self.code}_rate_limited",
                               details={"retry_after": r.headers.get("retry-after")})
        if r.status_code == 403:
            return Forbidden(f"{self.label} refused the request{detail}", code=f"{self.code}_forbidden")
        if r.status_code in (404, 410):
            return NotFound(f"{self.label} cannot find this, or the connection has no access to it.", code=f"{self.code}_not_found")
        if r.status_code == 409:
            return Conflict(f"{self.label} reported a conflict{detail}", code=f"{self.code}_conflict")
        return Invalid(f"{self.label} rejected the request{detail}", code=f"{self.code}_invalid")
