"""Route templates. Every framework's parameter syntax becomes `{}`."""

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

_PARAM = re.compile(r"^(\{.*\}|:.+|<.+>|\[.+\]|\*+)$")
_ID = re.compile(r"^(\d+|[0-9a-f]{8}-[0-9a-f-]{27,}|[0-9a-f]{16,}|[a-z]+_[0-9a-z]{20,})$", re.I)
_VERSION = re.compile(r"^v\d+$")
_ACTIONS = {"new", "create", "add", "edit", "update", "delete", "remove", "list", "index", "search", "view", "show"}
AUTH_AREAS = {
    "login": "auth.login", "signin": "auth.login", "sign-in": "auth.login", "logout": "auth.logout",
    "signout": "auth.logout", "sign-out": "auth.logout", "register": "auth.register", "signup": "auth.register",
    "sign-up": "auth.register", "forgot": "auth.reset", "forgot-password": "auth.reset", "reset": "auth.reset",
    "reset-password": "auth.reset", "password-reset": "auth.reset", "token": "auth.login", "session": "auth.login",
    "sessions": "auth.login",
}


def segments(path: str) -> list[str]:
    return [s for s in urlsplit(path).path.split("/") if s]


def normalize(path: str) -> str:
    """/items/{item_id}, /items/:id, /items/<int:id> and /items/42 all become /items/{}."""
    return "/" + "/".join("{}" if _PARAM.match(s) or _ID.match(s) else s for s in segments(path))


def endpoint_key(method: str | None, path: str) -> str:
    return f"{(method or 'ANY').upper()} {normalize(path)}"


def match(path: str, templates: Iterable[str]) -> tuple[str, bool] | None:
    """Best template for a path, and whether the whole path matched. A match on the end only (exact=False) covers
    routers mounted under a prefix that static analysis could not resolve."""
    want = segments(normalize(path))
    best: tuple[tuple[bool, int, int], str] | None = None
    for t in templates:
        have = segments(normalize(t))
        if not have and want:
            continue
        tail = want[len(want) - len(have):] if len(have) <= len(want) else None
        if tail is None or any(h not in ("{}", w) for h, w in zip(have, tail, strict=True)):
            continue
        exact = len(have) == len(want)
        literals = sum(h != "{}" for h in have)
        if not exact and not literals:
            continue
        score = (exact, literals, len(have))
        if best is None or score > best[0]:
            best = (score, t)
    return (best[1], best[0][0]) if best else None


def area(path: str) -> tuple[str, str]:
    """(feature key, name) for a UI or API path. /api/v1/items/{id}/edit and /items are the same area."""
    parts = [s.lower() for s in segments(normalize(path)) if s != "api" and not _VERSION.match(s)]
    for s in parts:
        if s in AUTH_AREAS:
            key = AUTH_AREAS[s]
            return key, {"auth.login": "Sign in", "auth.logout": "Sign out", "auth.register": "Registration",
                         "auth.reset": "Password reset"}[key]
    words = []
    for s in parts:
        if s == "{}" or s in _ACTIONS:
            break
        words.append(re.sub(r"\.\w+$", "", s))
        if s not in ("admin", "auth", "account"):
            break
    if not words:
        return "home", "Home"
    return "area." + "/".join(_singular(w) for w in words), " ".join(w.replace("-", " ").replace("_", " ") for w in words).capitalize()


def _singular(w: str) -> str:
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    return w[:-1] if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 3 else w


def is_admin(path: str) -> bool:
    return any(re.fullmatch(r"admin\w*|backoffice|superuser", s, re.I) for s in segments(path))
