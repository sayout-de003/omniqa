"""Values from a JSON schema, repeatable for one random generator. Text carries {{unique}}, so that playing the same
sequence again creates new records and does not collide with the first ones."""

import copy
import re
from random import Random
from typing import Any

UNIQUE = "{{unique}}"
UNIQUE_LENGTH = 8  # Placeholders.unique: four random bytes in hex
_NUMBERS = (1, 2, 3, 5, 10, 100)
_FORMATS = {"date": "2027-03-15", "date-time": "2027-03-15T10:00:00Z", "time": "10:00:00", "uri": "https://example.com/",
            "uuid": "00000000-0000-4000-8000-000000000001", "ipv4": "192.0.2.1", "hostname": "example.com"}
MAX_DEPTH = 6


def plain(schema: Any) -> dict[str, Any]:
    """The schema without its null alternative, and with the parts of allOf put together."""
    s = schema if isinstance(schema, dict) else {}
    options = [x for x in s.get("anyOf") or s.get("oneOf") or [] if isinstance(x, dict) and x.get("type") != "null"]
    if options:
        return plain(options[0])
    if isinstance(s.get("type"), list):
        return {**s, "type": next((k for k in s["type"] if k != "null"), "null")}
    if s.get("allOf"):
        out = {k: v for k, v in s.items() if k != "allOf"}
        for part in map(plain, s["allOf"]):
            out = {**out, **part, "properties": {**out.get("properties", {}), **part.get("properties", {})},
                   "required": [*out.get("required", []), *part.get("required", [])]}
        return out
    return s


def bounds(s: dict[str, Any], step: float) -> tuple[float | None, float | None]:
    """The smallest and the largest value that is allowed. Both notations of an exclusive limit are read."""
    low, high = s.get("minimum"), s.get("maximum")
    for name, sign in (("exclusiveMinimum", 1), ("exclusiveMaximum", -1)):
        limit = s.get(name)
        if limit is True:
            limit = low if sign > 0 else high
        if isinstance(limit, int | float) and not isinstance(limit, bool):
            low, high = (limit + step, high) if sign > 0 else (low, limit - step)
    return low, high


class Values:
    def __init__(self, random: Random):
        self.random = random
        self.count = 0

    def make(self, schema: Any, name: str = "", depth: int = 0) -> Any:
        s, r = plain(schema), self.random
        if "const" in s:
            return s["const"]
        if s.get("enum"):
            return r.choice(s["enum"])
        if s.get("example") is not None and r.random() < 0.5:
            return copy.deepcopy(s["example"])
        kind = s.get("type") or ("object" if "properties" in s else "string")
        if kind == "object":
            if depth >= MAX_DEPTH:
                return {}
            need = set(s.get("required") or [])
            return {n: self.make(p, n, depth + 1) for n, p in (s.get("properties") or {}).items()
                    if n in need or (r.random() < 0.6 and not (isinstance(p, dict) and p.get("readOnly")))}
        if kind == "array":
            low, high = int(s.get("minItems") or 0), int(s.get("maxItems") or 3)
            size = min(max(low, r.choice((1, 1, 2, 0))), max(high, low))
            return [self.make(s.get("items") or {}, name, depth + 1) for _ in range(size)]
        if kind == "boolean":
            return r.random() < 0.5
        if kind in ("integer", "number"):
            return self._number(s, kind == "integer")
        return None if kind == "null" else self._text(s, name)

    def _number(self, s: dict[str, Any], whole: bool) -> int | float:
        step = s.get("multipleOf") or (1 if whole else 0.01)
        low, high = bounds(s, step)
        options = [n for n in _NUMBERS if (low is None or n >= low) and (high is None or n <= high)]
        if not whole:
            options += [n for n in (0.01, 9.99, 19.95) if (low is None or n >= low) and (high is None or n <= high)]
        # The edges are where limits break.
        options += [n for n in (low, high) if n is not None and abs(n) < 1e9] * 2 or [low if low is not None else high or 1]
        found = self.random.choice(options)
        if s.get("multipleOf"):
            found = round(found / step) * step
        return int(found) if whole else round(found, 4)

    def _text(self, s: dict[str, Any], name: str) -> str:
        self.count += 1
        kind = s.get("format")
        if kind == "email" or "email" in name.lower():
            return f"omniqa-{UNIQUE}-{self.count}@example.com"
        if kind in _FORMATS:
            return _FORMATS[kind]
        if kind == "password" or "password" in name.lower():
            return f"Omniqa-9!{UNIQUE}"
        if s.get("pattern"):
            return from_pattern(s["pattern"], self.random) or UNIQUE
        low, high = int(s.get("minLength") or 0), int(s.get("maxLength") or 200)
        tail = f"-{self.count}"
        if high < UNIQUE_LENGTH + len(tail):
            return "".join(self.random.choice("abcdefghjkmnpqrstuvwxyz") for _ in range(max(low, min(high, 6))))
        text = UNIQUE + tail
        return text + "x" * max(0, low - UNIQUE_LENGTH - len(tail))


def from_pattern(pattern: str, random: Random) -> str | None:
    """Text for the common part of the regular expression language. None when the result does not match."""
    from re import _constants as c
    from re import _parser

    def one(op: Any, value: Any) -> str:
        if op is c.LITERAL:
            return chr(value)
        if op is c.IN:
            allowed = [x for x in map(chr, range(48, 123)) if _in(value, x)]
            return random.choice(allowed) if allowed else "-"
        if op in (c.MAX_REPEAT, c.MIN_REPEAT):
            low, high, inner = value
            return "".join(join(inner) for _ in range(max(low, min(high, low if low else 1))))
        if op is c.SUBPATTERN:
            return join(value[-1])
        if op is c.BRANCH:
            return join(random.choice(value[1]))
        return "a" if op in (c.ANY, c.NOT_LITERAL) else ""

    def join(parts: Any) -> str:
        return "".join(one(op, value) for op, value in parts)

    def _in(parts: Any, x: str) -> bool:
        negate = parts[0][0] is c.NEGATE
        hit = any((op is c.LITERAL and chr(v) == x) or (op is c.RANGE and v[0] <= ord(x) <= v[1])
                  or (op is c.CATEGORY and re.match({c.CATEGORY_DIGIT: r"\d", c.CATEGORY_WORD: r"\w"}.get(v, r"(?!)"), x))
                  for op, v in parts if op is not c.NEGATE)
        return hit != negate

    try:
        text = join(_parser.parse(pattern))
        return text if re.search(pattern, text) else None
    except (re.error, TypeError, ValueError, OverflowError):
        return None


def broken(schema: Any, body: dict[str, Any], keep: set[str], random: Random) -> dict[str, Any]:
    """The body with one rule of its schema broken: a missing field, null, or a value just outside a limit."""
    s = plain(schema)
    options: list[tuple[str, Any]] = []
    for name in body:
        if name in keep:
            continue
        p = plain((s.get("properties") or {}).get(name))
        if name in (s.get("required") or []):
            options += [(name, ...), (name, None)]
        if p.get("type") in ("integer", "number"):
            low, high = bounds(p, 1)
            options += [(name, (low if low is not None else 0) - 1)] * 2
            options += [(name, high + 1)] if high is not None else []
    if not options:
        return body
    name, value = random.choice(options)
    out = {k: v for k, v in body.items() if k != name}
    return out if value is ... else {**out, name: value}


def merge(made: Any, fixed: Any) -> Any:
    """`fixed` wins. Lists are merged entry by entry, so that generated quantities stay beside fixed references."""
    if isinstance(fixed, dict):
        base = made if isinstance(made, dict) else {}
        return {**base, **{k: merge(base.get(k), v) for k, v in fixed.items()}}
    if isinstance(fixed, list) and fixed:
        base = made if isinstance(made, list) else []
        return [merge(base[i] if i < len(base) else None, v) for i, v in enumerate(fixed)]
    return copy.deepcopy(fixed)


_REF = re.compile(r"\{(\w+)\}")


def fill(value: Any, refs: dict[str, Any]) -> Any:
    """'{order_id}' becomes the value itself, and keeps its type when it is the whole text. {{unique}} stays."""
    if isinstance(value, str):
        whole = _REF.fullmatch(value)
        if whole and whole.group(1) in refs:
            return refs[whole.group(1)]
        return re.sub(r"(?<!\{)\{(\w+)\}(?!\})", lambda m: str(refs.get(m.group(1), m.group(0))), value)
    if isinstance(value, dict):
        return {k: fill(v, refs) for k, v in value.items()}
    return [fill(v, refs) for v in value] if isinstance(value, list) else value
