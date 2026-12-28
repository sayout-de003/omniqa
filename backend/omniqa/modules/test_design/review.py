"""Whether a scenario can prove anything. Pure functions, used for generated and for model-made scenarios."""

import itertools
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from omniqa_contracts.expressions import InvalidExpression, NotEvaluable, parse_expression
from omniqa_contracts.scenario import (
    Assertion,
    Click,
    Drag,
    Extract,
    Fill,
    FindRecord,
    HttpRequest,
    Login,
    Press,
    ScenarioSpec,
    Step,
    Together,
    Upload,
    UseSession,
    http_requests,
)

_PLACEHOLDER = re.compile(r"\{\{\s*([\w.-]+)\s*\}\}")  # as the worker reads them
_SAFE = {"GET", "HEAD", "OPTIONS"}
_HEALTH = {"no_server_error", "no_console_error"}  # true for almost every page: says nothing about a business rule
_ANSWER = {"json_path", "json_schema", "same_status_all", "count_success"}
_RECORD = {"record_found", "record_shows", "record_count", "record_absent"}
_SAMPLES = (-1000, -1, 0, 0.5, 1, 2, 1000)


def _every_number(op: str, number: float | None, low: float = 0) -> bool:
    """Whether each value from `low` upwards satisfies the comparison."""
    return number is not None and ((op == "gte" and number <= low) or (op == "gt" and number < low) or (op == "ne" and number < low))


def always_passes(a: Assertion) -> bool:
    text = str(a.value if a.value is not None else "")
    match a.kind:
        case "http_status":
            codes = set(a.one_of or [])
            return (any(200 <= c < 300 for c in codes) and any(400 <= c < 500 for c in codes) and any(c >= 500 for c in codes)) if codes \
                else _every_number(a.op, a.number, 100) or (a.op in ("lt", "lte") and (a.number or 0) > 599)
        case "same_status_all":
            return {200, 400, 500} <= {c // 100 * 100 for c in a.one_of or []}
        case "count_success" | "element_count" | "record_count":
            return _every_number(a.op, a.number)
        case "response_time_ms":
            return _every_number(a.op, a.number) or (a.op in ("lt", "lte") and (a.number or 0) >= 600_000)
        case "text_visible" | "url_matches":
            return not text.strip() or (a.kind == "url_matches" and re.sub(r"[\^$()]", "", text) in (".*", ".+", ".", "/", ""))
        case "json_path":
            return a.op == "exists" and a.value is False and not a.expression
        case "json_schema":
            return not {k for k in a.json_schema or {} if k not in ("title", "description", "example", "$schema", "default")}
        case "expression":
            return _tautology(a.expression or "")
    return False


def _tautology(text: str) -> bool:
    try:
        e = parse_expression(text)
    except InvalidExpression:
        return False  # reported on its own
    names, seen = sorted(e.names), False
    for values in itertools.islice(itertools.product(_SAMPLES, repeat=min(len(names), 4)), 2500):
        try:
            # Names beyond the fourth get values of their own, so that no two of them always agree.
            if not e.evaluate({n: values[i % 4] + 7 * (i // 4) for i, n in enumerate(names)}):
                return False
            seen = True
        except NotEvaluable:
            continue
    return seen


def _acts(do: Any) -> bool:
    if isinstance(do, HttpRequest | Together):
        return any(r.method not in _SAFE for r in http_requests(do))
    return isinstance(do, Click | Press | Fill | Drag | Upload) or do.action in ("select", "set_checked", "swipe", "launch_app", "open_link")


@dataclass(frozen=True)
class _Captured:
    acts: int
    place: str
    source: str
    expression: str


def review(spec: ScenarioSpec) -> list[str]:
    """Why the scenario proves nothing, in sentences for people. Empty = good."""
    out: list[str] = []
    counting = [s for s in spec.steps if not s.setup]
    checks = [a for s in counting for a in s.assertions]
    if not checks:
        out.append("It checks nothing" + (" after it has prepared the situation." if len(counting) < len(spec.steps) else "."))
    elif all(map(always_passes, checks)):
        out.append("Its checks pass whatever the application does.")
    elif all(a.kind in _HEALTH for a in checks) and spec.rule_keys:
        out.append("It is meant to test a business rule, but it only looks for crashes.")
    elif not any(s.assertions for s in counting if not s.optional):
        out.append("All its checks are in optional steps, so it can pass without checking anything.")
    out += _flow(spec)
    return list(dict.fromkeys(out))


def _flow(spec: ScenarioSpec) -> list[str]:
    """Follows the values through the steps, in their order."""
    out: list[str] = []
    known: dict[str, _Captured] = {}
    account = bool(spec.user_role)
    acts, place, answered, looked = 0, "", False, False
    for n, s in enumerate([*spec.steps, *spec.cleanup], 1):
        here = f"Step {n} ({s.title[:60]})"
        out += _unknown(here, s.do.model_dump(mode="json"), known, account)
        if isinstance(s.do, Login | UseSession) and s.do.role:
            account = True
        if isinstance(s.do, HttpRequest | Together):
            place = json.dumps([r.model_dump(mode="json", include={"method", "url", "query"}) for r in http_requests(s.do)])
            answered = True
        elif s.do.action in ("navigate", "reload", "go_back"):
            place = getattr(s.do, "url", place)
        acts += _acts(s.do)
        looked = looked or isinstance(s.do, FindRecord)
        if isinstance(s.do, Extract):
            known[s.do.var] = _Captured(acts, place, s.do.source, s.do.expression)
        for a in s.assertions:
            out += _unknown(here, [a.value, a.target.model_dump(mode="json") if a.target else None], known, account)
            if a.kind == "expression":
                out += _expression(here, a.expression or "", known)
            if a.kind in _ANSWER and not answered:
                out.append(f"{here} checks the answer of a request, but no request was sent.")
            if a.kind in _RECORD and not looked:
                out.append(f"{here} checks a record that no step looked for.")
    return out


def _unknown(here: str, value: Any, known: dict[str, _Captured], account: bool) -> list[str]:
    out = []
    for name in _PLACEHOLDER.findall(json.dumps(value, ensure_ascii=False)):
        if name == "unique" or name.startswith("data."):
            continue
        if name in ("account.username", "account.password"):
            if not account:
                out.append(f"{here} uses {name}, but the scenario has no role.")
        elif not (name.startswith("vars.") and name[5:] in known):
            out.append(f"{here} uses {name[:60]}, which nothing has captured.")
    return out


def _expression(here: str, text: str, known: dict[str, _Captured]) -> list[str]:
    try:
        names = sorted(parse_expression(text, known).names)
    except InvalidExpression as e:
        return [f"{here}: {e}."]
    if not names:
        return [f"{here} compares constants."]
    for a, b in itertools.combinations(names, 2):
        if known[a] == known[b]:
            return [f"{here} compares {a} with {b}, but nothing happened between reading them."]
    return []


# ---------------------------------------------------------------- duplicates
def signature(spec: ScenarioSpec) -> str:
    """What it does and checks, without names and descriptions."""
    def step(s: Step) -> Any:
        return [s.do.model_dump(mode="json", exclude={"target": {"description"}}), sorted(
            json.dumps(a.model_dump(mode="json", include={"kind", "target", "value", "expression", "op", "number", "one_of", "json_schema"}), sort_keys=True)
            for a in s.assertions)]

    names: dict[str, str] = {}
    text = json.dumps([spec.adapter, spec.user_role, spec.persona, [step(s) for s in spec.steps]], sort_keys=True)
    for var in [s.do.var for s in spec.steps if isinstance(s.do, Extract)]:
        names.setdefault(var, f"v{len(names)}")
    for var, plain in sorted(names.items(), key=lambda x: -len(x[0])):
        text = re.sub(rf"\b{re.escape(var)}\b", plain, text)
    return text


def sound(specs: Iterable[ScenarioSpec], known: Iterable[ScenarioSpec] = ()) -> tuple[list[ScenarioSpec], dict[str, list[str]]]:
    """(the scenarios worth running, why each other one was dropped)"""
    seen = {signature(s) for s in known}
    keys: set[str] = set()
    good, dropped = [], {}
    for s in specs:
        reasons = review(s)
        mark = signature(s)
        if s.key in keys or mark in seen:
            reasons.append("Another scenario does the same.")
        if reasons:
            dropped.setdefault(s.key, reasons)
            continue
        seen.add(mark)
        keys.add(s.key)
        good.append(s)
    return good, dropped
