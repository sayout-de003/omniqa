import re
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlsplit

from .errors import TestDefect

_ID_SEGMENT = re.compile(
    r"^(\d+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{16,}|[a-z]{2,8}_[0-9a-z]{12,}|"
    r"[0-9A-HJKMNP-TV-Z]{26}|(?=[\w-]*\d)(?=[\w-]*[A-Z])[\w-]{20,})$")


def route_of(url: str) -> str:
    """/items/42?x=1 -> /items/{id}. A hash route (#/x) is part of the route; other fragments are not."""
    p = urlsplit(url)
    segments = ["{id}" if _ID_SEGMENT.match(s) else s for s in p.path.split("/")]
    route = "/".join(segments) or "/"
    if len(route) > 1:
        route = route.rstrip("/") or "/"
    if p.fragment.startswith(("/", "!/")):
        route += "#" + "/".join("{id}" if _ID_SEGMENT.match(s) else s for s in p.fragment.split("?")[0].split("/"))
    return route


def absolute(base_url: str, url: str) -> str:
    """Paths resolve against the origin and keep a base path only when they are relative ("items")."""
    return urljoin(base_url if base_url.endswith("/") or url.startswith("/") else base_url + "/", url)


@dataclass
class Placeholders:
    unique: str = field(default_factory=lambda: secrets.token_hex(4))
    account: Any = None
    vars: dict[str, str] = field(default_factory=dict)
    data: dict[str, str] = field(default_factory=dict)  # ScenarioSpec.test_data: only what the scenario uses
    _numbers: dict[str, int | float] = field(default_factory=dict, repr=False)

    _RE = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")

    def _one(self, m: re.Match) -> str:
        name = m.group(1)
        if name == "unique":
            return self.unique
        if name in ("account.username", "account.password"):
            if self.account is None:
                raise TestDefect(f"{name} is used but the scenario has no account for its role")
            return getattr(self.account, name.split(".")[1])
        if name.startswith("vars.") and name[5:] in self.vars:
            return self.vars[name[5:]]
        if name.startswith("data.") and name[5:] in self.data:
            return self.data[name[5:]].replace("{{unique}}", self.unique)
        raise TestDefect(f"Unknown placeholder {{{{{name}}}}}")

    def keep_type(self, name: str, value: Any) -> None:
        """A captured JSON number stays a number inside a JSON body: many APIs refuse "5" as an id."""
        self._numbers.pop(name, None)
        if isinstance(value, int | float) and not isinstance(value, bool):
            self._numbers[name] = value

    def resolve(self, v: Any, body: bool = False) -> Any:
        if isinstance(v, str):
            whole = self._RE.fullmatch(v) if body else None
            if whole and (name := whole.group(1).removeprefix("vars.")) != whole.group(1) and name in self._numbers:
                return self._numbers[name]
            return self._RE.sub(self._one, v)
        if isinstance(v, dict):
            return {k: self.resolve(x, body or k == "json_body") for k, x in v.items()}
        if isinstance(v, list):
            return [self.resolve(x, body) for x in v]
        return v

    def model(self, m):
        return type(m).model_validate(self.resolve(m.model_dump()))


MISSING = object()


def json_path(doc: Any, path: str | None) -> Any:
    """Dotted path: data.items.0.id, optional leading `$.`, brackets accepted, `length` of a list or object."""
    cur = doc
    for part in re.sub(r"\[['\"]?([^\]'\"]+)['\"]?\]", r".\1", (path or "").removeprefix("$")).split("."):
        if not part:
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        elif part == "length" and isinstance(cur, list | dict | str):
            cur = len(cur)
        else:
            return MISSING
    return cur


def compare(op: str, actual: Any, expected: Any) -> bool:
    if op == "exists":
        return (actual is not MISSING) == (expected is not False)
    if actual is MISSING:
        return op == "ne"
    if op == "contains":
        if isinstance(actual, str):
            return str(expected).lower() in actual.lower()
        return isinstance(actual, list | dict) and expected in actual
    if op in ("eq", "ne"):
        same = actual == expected or (not isinstance(actual, list | dict | bool | type(None))
                                      and str(actual) == str(expected))
        return same if op == "eq" else not same
    try:
        a, b = float(actual), float(expected)
    except (TypeError, ValueError):
        return False
    return {"lt": a < b, "lte": a <= b, "gt": a > b, "gte": a >= b}[op]
