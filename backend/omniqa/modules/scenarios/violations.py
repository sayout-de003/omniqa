"""Request bodies that break one stated rule each, and bodies exactly on a limit. Pure and repeatable."""

import copy
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from omniqa_contracts.enums import Severity as S

MAX_DEPTH = 3
_REFERENCE = re.compile(r"(^|[_.])ids?$|[a-z]Ids?$")  # names another record, which has to exist whatever the limit is
LONG = 100_000


def names_record(name: str) -> bool:
    return bool(_REFERENCE.search(name))


_WRONG = {"string": 12345, "integer": "not a number", "number": "not a number", "boolean": "not a boolean", "array": "not a list",
          "object": "not an object"}
_FORMATS = {"email": "not-an-email", "date": "2027-13-45", "date-time": "yesterday", "uuid": "not-a-uuid", "uri": "not a link"}


@dataclass
class Case:
    key: str
    title: str
    body: Any
    severity: S = S.MEDIUM
    accepted: bool = False  # on the limit: a correct API takes it
    only_no_crash: bool = False
    inside: Any = None  # with `accepted`: the same body with a value just inside the limit


def core(schema: Any) -> tuple[dict[str, Any], bool]:
    """(the schema without its null alternative, whether null is allowed)"""
    s = schema if isinstance(schema, dict) else {}
    options = s.get("anyOf") or s.get("oneOf")
    if options:
        real = [x for x in options if x.get("type") != "null"]
        null = len(real) < len(options)
        return (core(real[0])[0], null) if len(real) == 1 else ({}, True)  # several shapes: too uncertain to break
    kind = s.get("type")
    if isinstance(kind, list):
        real = [k for k in kind if k != "null"]
        return ({**s, "type": real[0]}, "null" in kind) if len(real) == 1 else ({}, True)
    if s.get("allOf"):
        merged: dict[str, Any] = {k: v for k, v in s.items() if k != "allOf"}
        for part in s["allOf"]:
            inner = core(part)[0]
            merged = {**merged, **inner, "properties": {**merged.get("properties", {}), **inner.get("properties", {})},
                      "required": [*merged.get("required", []), *inner.get("required", [])]}
        return merged, False
    # A schema that states no type at all allows null as well.
    return s, "type" not in s and "properties" not in s


def number(s: dict[str, Any], low: bool) -> tuple[float, bool] | None:
    """(limit, whether the limit itself is allowed). Both notations of an exclusive limit are read."""
    plain, strict = s.get("minimum" if low else "maximum"), s.get("exclusiveMinimum" if low else "exclusiveMaximum")
    if isinstance(strict, int | float) and not isinstance(strict, bool):
        return strict, False
    return (plain, strict is not True) if isinstance(plain, int | float) and not isinstance(plain, bool) else None


def bad_text(s: dict[str, Any]) -> str | None:
    """Text of an allowed length that does not match the pattern."""
    try:
        pattern = re.compile(s["pattern"])
    except (KeyError, re.error, TypeError):
        return None
    size = max(s.get("minLength", 1), 1)
    for piece in ("!", " ", "a", "Z", "0", "~#"):
        text = (piece * size)[: s.get("maxLength", 10_000)]
        if len(text) >= s.get("minLength", 0) and not pattern.search(text):
            return text
    return None


def _field(name: str, label: str, s: dict[str, Any], nullable: bool) -> Iterator[Case]:
    """The new value is in `body`; the caller puts it into the complete body."""
    kind = s.get("type") or ("object" if "properties" in s else None)
    if kind in _WRONG:
        words = {"integer": "text", "number": "text", "string": "a number", "boolean": "text", "array": "text", "object": "text"}[kind]
        yield Case(f"type_{name}", f"with {words} in {label}", _WRONG[kind], S.LOW if kind == "string" else S.MEDIUM)
        if not nullable:
            yield Case(f"null_{name}", f"with null in {label}", None, S.LOW)
    if kind in ("integer", "number"):
        step = 1
        for low, short, words in ((True, "min", "below its minimum"), (False, "max", "above its maximum")):
            if limit := number(s, low):
                edge, allowed = limit
                yield Case(f"{short}_{name}", f"with {label} {words}", (edge - step if low else edge + step) if allowed else edge)
                if allowed and not _REFERENCE.search(name):
                    yield Case(f"accepts_{short}_{name}", f"with {label} at its {short}imum", edge, S.LOW, accepted=True,
                               inside=edge + step if low else edge - step)
    elif kind == "string":
        limit = s.get("maxLength")
        plain = not s.get("enum") and not s.get("pattern") and not s.get("format")
        if limit is not None and limit <= 5000:
            yield Case(f"long_{name}", f"with {label} above its length limit", "L" * (limit + 1), S.LOW)
            if plain and limit:
                yield Case(f"accepts_long_{name}", f"with {label} at its length limit", "L" * limit, S.LOW, accepted=True, inside="L" * (limit - 1))
        elif limit is None and plain:
            yield Case(f"huge_{name}", f"with {LONG:,} characters in {label}", "L" * LONG, S.LOW, only_no_crash=True)
        if s.get("minLength"):
            yield Case(f"short_{name}", f"with {label} below its minimum length", "x" * (s["minLength"] - 1))
        if s.get("enum"):
            yield Case(f"enum_{name}", f"with an unknown value in {label}", "omniqa-unknown")
        elif s.get("format") in _FORMATS:
            what = {"email": "an invalid email"}.get(s["format"], f"an invalid {s['format']}")
            yield Case(f"{s['format']}_{name}", f"with {what} in {label}", _FORMATS[s["format"]])
        if (text := bad_text(s)) is not None:
            yield Case(f"pattern_{name}", f"with {label} in the wrong form", text)


def _walk(schema: Any, value: Any, path: tuple, depth: int) -> Iterator[tuple[tuple, Case | None, str]]:
    """(path to replace, case, name). A case of None means that the field at the path is left out."""
    s, _ = core(schema)
    if not isinstance(value, dict) or depth > MAX_DEPTH:
        return
    props = s.get("properties") or {}
    for name in dict.fromkeys(s.get("required") or []):
        if name in value:
            yield (*path, name), None, ".".join([*map(str, path), name])
    if s.get("additionalProperties") is False:
        label = ".".join(map(str, path))
        yield (*path, "omniqa_extra"), Case(f"extra_{label}".rstrip("_"), "with a field the description does not allow", "x", S.LOW), ""
    for name, p in props.items():
        inner, nullable = core(p)
        here, label = (*path, name), ".".join([*map(str, path), name])
        for case in _field(label, label, inner, nullable):
            yield here, case, label
        child = value.get(name)
        if inner.get("type") == "array":
            items, _ = core(inner.get("items"))
            sample = child[0] if isinstance(child, list) and child else None
            if inner.get("minItems"):
                yield here, Case(f"few_{label}", f"with too few entries in {label}", (child or [])[: inner["minItems"] - 1]), label
            if sample is not None and 0 < inner.get("maxItems", 0) <= 100:
                yield here, Case(f"many_{label}", f"with too many entries in {label}", [sample] * (inner["maxItems"] + 1)), label
            if isinstance(sample, dict):
                yield from _walk(items, sample, (*here, 0), depth + 1)
        elif isinstance(child, dict):
            yield from _walk(inner, child, here, depth + 1)


def _with(body: Any, path: tuple, value: Any, leave_out: bool = False) -> Any:
    out = copy.deepcopy(body)
    place = out
    for step in path[:-1]:
        place = place[step]
    if leave_out:
        del place[path[-1]]
    else:
        place[path[-1]] = value
    return out


def cases(schema: Any, body: Any, limit: int = 40) -> list[Case]:
    """`body` is a valid example of the inlined `schema`. Broken rules come first, one per field before a second one."""
    found: list[Case] = []
    for path, case, name in _walk(schema, body, (), 0):
        if case is None:
            found.append(Case(f"missing_{name}", f"without {name}", _with(body, path, None, leave_out=True)))
        else:
            found.append(Case(case.key, case.title, _with(body, path, case.body), case.severity, case.accepted, case.only_no_crash,
                              _with(body, path, case.inside) if case.accepted else None))
    order = {"missing": 0, "type": 1, "min": 1, "max": 1, "enum": 1, "extra": 2, "accepts": 4, "huge": 5}
    found.sort(key=lambda c: order.get(c.key.split("_")[0], 3))
    return found[:limit]


def query_cases(name: str, schema: Any, required: bool) -> list[tuple[str, str, str | None]]:
    """(case, title, value) for a query parameter; the value None leaves it out."""
    s, _ = core(schema)
    out: list[tuple[str, str, str | None]] = [("missing", f"without {name}", None)] if required else []
    for c in _field(name, name, s, True):
        kind = c.key.split("_")[0]
        # Everything in a query is text, so text itself is never the wrong type there.
        if not c.accepted and not c.only_no_crash and kind != "null" and not (kind == "type" and s.get("type") not in ("integer", "number", "boolean")):
            out.append((kind, c.title, str(c.body)))
    return out
