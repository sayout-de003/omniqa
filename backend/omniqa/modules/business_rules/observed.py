"""Rules that the running application shows about itself: limits on its forms and in its OpenAPI description. Pure functions."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from omniqa_contracts.discovery import ControlInfo, DiscoveryBundle
from omniqa_contracts.naming import entity_name, field_name, resource
from omniqa_contracts.quality import LimitRule, RequiredRule, Rule, TransitionRule

from ..knowledge_graph.paths import normalize

_NUMBER = re.compile(r"-?\d+(\.\d+)?")
_FIELD = re.compile(r"[A-Za-z][\w.\-\[\]]{0,79}")
_STATUS = re.compile(r"(^|_)(status|state|stage|phase)$")
_HIDDEN = re.compile(r"csrf|token|captcha|honeypot|nonce", re.I)
_EMPTY = re.compile(r"^\W*$|^(select|choose|please|any|all|none)\b", re.I)


@dataclass(frozen=True)
class Seen:
    key: str
    definition: Rule
    ref: dict[str, Any]


def _limit(entity: str, name: str, low: float | None, high: float | None, of: str, exclusive: bool = False) -> LimitRule | None:
    low = None if of == "length" and low == 0 else low
    if low is None and high is None:
        return None
    return LimitRule(entity=entity, field=name, minimum=low, maximum=high, of=of, exclusive=exclusive)  # type: ignore[arg-type]


def _attribute(c: ControlInfo, name: str) -> float | None:
    text = c.attributes.get(name, "").strip()
    return float(text) if _NUMBER.fullmatch(text) else None


def of_forms(bundle: DiscoveryBundle) -> Iterator[Seen]:
    for p in bundle.pages:
        for form in p.forms:
            if form.purpose not in ("create", "edit", "register", "other") or form.method.lower() == "get" and form.purpose == "other":
                continue
            entity = resource(p.route) or resource(form.action)
            if not entity:
                continue
            for c in form.fields:
                name = (c.field_name or "").strip()
                if not _FIELD.fullmatch(name) or _HIDDEN.search(name) or c.disabled or c.input_type in ("hidden", "submit", "button"):
                    continue
                found: list[Rule | None] = []
                if c.input_type in ("number", "range"):  # on a date, min and max are dates
                    found.append(_limit(entity, name, _attribute(c, "min"), _attribute(c, "max"), "value"))
                elif c.kind in ("input", "textarea"):
                    found.append(_limit(entity, name, _attribute(c, "minlength"), _attribute(c, "maxlength"), "length"))
                if c.required and c.kind not in ("checkbox", "radio"):
                    found.append(RequiredRule(entity=entity, field=name))
                options = list(dict.fromkeys(o.strip() for o in c.options if not _EMPTY.search(o.strip())))
                if c.kind == "select" and _STATUS.search(field_name(name)) and 2 <= len(options) <= 30:
                    found.append(TransitionRule(entity=entity, field=name, states=options))
                for d in found:
                    if d is not None:
                        yield Seen(_key(d, name, p.route), d, {"kind": "form", "route": p.route, "url": p.url, "form": form.name or form.key,
                                                               "evidence_id": p.screenshot_evidence_id})


def _key(d: Any, name: str, where: str) -> str:
    kind = "limit.length" if getattr(d, "of", "") == "length" else d.type
    return f"observed:{kind}:{entity_name(d.entity)}.{field_name(name)}:{where}"[:300]


def _resolve(document: dict[str, Any], schema: Any, depth: int = 0) -> dict[str, Any]:
    if not isinstance(schema, dict) or depth > 8:
        return {}
    ref = schema.get("$ref")
    if isinstance(ref, str):
        node: Any = document
        for part in ref.removeprefix("#/").split("/") if ref.startswith("#/") else ["?"]:
            node = node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, dict) else None
        return _resolve(document, node, depth + 1)
    if isinstance(schema.get("allOf"), list):
        merged: dict[str, Any] = {k: v for k, v in schema.items() if k != "allOf"}
        for part in schema["allOf"]:
            found = _resolve(document, part, depth + 1)
            properties = {**(merged.get("properties") or {}), **(found.get("properties") or {})}
            required = [*(merged.get("required") or []), *(found.get("required") or [])]
            merged = {**found, **merged, "properties": properties, "required": required}
        return merged
    choices = schema.get("anyOf") or schema.get("oneOf")
    if isinstance(choices, list):  # int | null
        real = [c for c in choices if not (isinstance(c, dict) and c.get("type") == "null")]
        return _resolve(document, real[0], depth + 1) if len(real) == 1 else {}
    return schema


def _real(v: Any) -> float | None:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _of_property(entity: str, name: str, s: dict[str, Any]) -> Iterator[Rule]:
    low, high = _real(s.get("minimum")), _real(s.get("maximum"))
    # OpenAPI 3.0 has a flag beside the limit, 3.1 the limit itself.
    over = _real(s.get("exclusiveMinimum")) if s.get("exclusiveMinimum") is not True else low
    under = _real(s.get("exclusiveMaximum")) if s.get("exclusiveMaximum") is not True else high
    if s.get("type") == "integer":
        low, over = (over + 1 if over is not None else low), None
        high, under = (under - 1 if under is not None else high), None
    if over is None and under is None:
        ranges = [(low, high, False)]
    elif (over is not None or low is None) and (under is not None or high is None):
        ranges = [(over, under, True)]
    else:  # one end is part of the range and the other is not
        ranges = [(over, None, True), (None, high, False)] if over is not None else [(low, None, False), (None, under, True)]
    for a, b, exclusive in ranges:
        if d := _limit(entity, name, a, b, "value", exclusive):
            yield d
    pairs = (s.get("minLength"), s.get("maxLength")) if s.get("type") != "array" else (s.get("minItems"), s.get("maxItems"))
    if d := _limit(entity, name, _real(pairs[0]), _real(pairs[1]), "length"):
        yield d
    values = s.get("enum")
    if isinstance(values, list) and _STATUS.search(field_name(name)) and 2 <= len(values) <= 50 and all(isinstance(v, str) for v in values):
        yield TransitionRule(entity=entity, field=name, states=list(dict.fromkeys(values)))


def of_openapi(document: dict[str, Any] | None) -> Iterator[Seen]:
    paths = (document or {}).get("paths")
    for path, item in paths.items() if document and isinstance(paths, dict) else ():
        for method, op in item.items() if isinstance(item, dict) else ():
            if method.lower() not in ("post", "put", "patch") or not isinstance(op, dict):
                continue
            body = _resolve(document, op.get("requestBody"))
            content = body.get("content") if isinstance(body.get("content"), dict) else {}
            media = next((v for k, v in content.items() if "json" in k or "form" in k), None)
            schema = _resolve(document, media.get("schema")) if isinstance(media, dict) else {}
            properties, entity = schema.get("properties"), resource(path)
            if not isinstance(properties, dict) or not entity:
                continue
            where = f"{method.upper()} {normalize(path)}"
            required = schema.get("required") if isinstance(schema.get("required"), list) else []
            for name, raw in properties.items():
                s = _resolve(document, raw)
                if not _FIELD.fullmatch(str(name)) or s.get("readOnly"):
                    continue
                found: list[Rule] = list(_of_property(entity, name, s))
                if name in required and "default" not in s:
                    found.append(RequiredRule(entity=entity, field=name))
                for i, d in enumerate(found):
                    part = ".max" if i and isinstance(d, LimitRule) and d.of == "value" else ""
                    yield Seen(_key(d, name, where + part), d, {"kind": "openapi", "operation": where})


def all_seen(bundle: DiscoveryBundle) -> list[Seen]:
    found: dict[str, Seen] = {}
    for x in (*of_forms(bundle), *of_openapi(bundle.openapi)):
        found.setdefault(x.key, x)
    return list(found.values())[:2000]
