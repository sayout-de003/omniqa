"""Removes credentials from everything that leaves the worker."""

import base64
import io
import json
import re
import zipfile
from typing import Any
from urllib.parse import quote, quote_plus

MASK = "[redacted]"
_KEY = r"(?:pass(?:word|wd|phrase)?|pwd|secret|client_secret|api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|token|jwt|session(?:_?id)?|csrf[\w-]*|authorization)"
_JSON_PAIR = re.compile(rf'("[\w-]*{_KEY}"\s*:\s*)"(?:[^"\\]|\\.)*"', re.I)
_FORM_PAIR = re.compile(rf"((?:^|[?&;\s])[\w.\[\]-]*{_KEY}=)[^&\s\"'<>]+", re.I)
_BEARER = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.I)
_JWT = re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")
SECRET_HEADERS = {"authorization", "cookie", "set-cookie", "proxy-authorization", "x-api-key", "x-csrf-token",
                  "x-auth-token"}


class Redactor:
    def __init__(self, passwords: list[str] = (), usernames: list[str] = ()):
        every = [p for p in passwords if p]
        # A password that is a dictionary-like word ("password", "admin") cannot be replaced everywhere without
        # destroying field names and routes. Those are still caught by the key/value patterns and in strict mode.
        distinctive = [p for p in every if len(p) >= 5 and not (p.isalpha() and p.islower() and len(p) <= 10)]
        names = [u for u in usernames if "@" in u]
        self._normal = self._compile(distinctive + names)
        self._strict = self._compile(every + names)

    @staticmethod
    def _compile(values: list[str]) -> re.Pattern | None:
        forms: set[str] = set()
        for v in values:
            forms |= {v, quote(v, safe=""), quote_plus(v), json.dumps(v)[1:-1]}
            if len(v) >= 8:
                forms.add(base64.b64encode(v.encode()).decode().rstrip("="))
        return re.compile("|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True))) if forms else None

    def add_secret(self, value: str) -> None:
        """A token obtained while running, such as a bearer token from a login call."""
        if len(value) >= 8:
            for name in ("_normal", "_strict"):
                extra, old = self._compile([value]), getattr(self, name)
                setattr(self, name, re.compile(f"{old.pattern}|{extra.pattern}") if old else extra)

    def text(self, s: str, *, strict: bool = False) -> str:
        pattern = self._strict if strict else self._normal
        if pattern:
            s = pattern.sub(MASK, s)
        s = _JSON_PAIR.sub(rf'\1"{MASK}"', s)
        s = _FORM_PAIR.sub(rf"\1{MASK}", s)
        return _JWT.sub(MASK, _BEARER.sub(rf"\1 {MASK}", s))

    def value(self, v: Any) -> Any:
        """Redacts every string inside a JSON-like value. Keys stay as they are."""
        if isinstance(v, str):
            return self.text(v)
        if isinstance(v, dict):
            return {k: self.value(x) for k, x in v.items()}
        if isinstance(v, list | tuple):
            return [self.value(x) for x in v]
        return v

    def headers(self, h: dict[str, str]) -> dict[str, str]:
        return {k: MASK if k.lower() in SECRET_HEADERS else self.text(v) for k, v in h.items()}

    def zip(self, data: bytes) -> bytes:
        """Rewrites a Playwright trace: it records typed values, request bodies and cookies."""
        out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist():
                raw = src.read(item)
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    dst.writestr(item.filename, raw)
                    continue
                if item.filename.endswith((".trace", ".network")):
                    text = re.sub(r'(\{"name":"(?:cookie|set-cookie|authorization|x-csrf-token|x-api-key)","value":)'
                                  r'"(?:[^"\\]|\\.)*"', rf'\1"{MASK}"', text, flags=re.I)
                dst.writestr(item.filename, self.text(text, strict=True))
        return out.getvalue()
