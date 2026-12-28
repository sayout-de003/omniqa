"""What a mission tried and what it did not. Only scenarios that reached a verdict count: a blocked one tried nothing."""

from collections import Counter
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.scenario import ScenarioSpec, Target

from ..knowledge_graph.paths import normalize
from ..scenarios.generators import Facts
from .workflows import Workflow

SHOWN = 100


def _part(tried: Iterable[str], known: Iterable[str]) -> dict[str, Any]:
    every = list(dict.fromkeys(known))
    done = set(tried) & set(every)
    left = [x for x in every if x not in done]
    return {"total": len(every), "tried": len(done), "not_tried": left[:SHOWN], "not_listed": max(0, len(left) - SHOWN)}


def _name(w: Workflow) -> str:
    return f"{w.label} ({w.page.route})"


def _same(t: Target) -> str:
    return t.model_dump_json(exclude={"description"})


def measure(facts: Facts, flows: list[Workflow], rules: dict[str, str], runs: list[tuple[ScenarioSpec, dict[str, Any] | None]]) -> dict[str, Any]:
    """`rules`: key -> statement. `runs`: scenarios that passed or failed, with the worker's result."""
    routes = {normalize(p.route): p.route for p in facts.pages}
    seen: set[str] = set()
    used: set[tuple[str, str]] = set()
    moves: set[tuple[str, str]] = set()
    rule_keys: set[str] = set()
    for spec, result in runs:
        rule_keys.update(spec.rule_keys)
        # Steps after a failed one were skipped and had no effect.
        steps = [s for s in (result or {}).get("steps", []) if s.get("status") not in ("skipped", "blocked")]
        reached = {s.get("index") for s in steps}
        here = [routes.get(normalize(urlsplit(s["url"]).path), "") for s in steps if s.get("url")]
        seen.update(filter(None, here))
        moves.update((a, b) for a, b in zip(here, here[1:], strict=False) if a and b and a != b)
        at = {s["index"]: routes.get(normalize(urlsplit(s["url"]).path), "") for s in steps if s.get("url") and "index" in s}
        for n, step in enumerate(spec.steps):
            target = getattr(step.do, "target", None)
            if n in reached and isinstance(target, Target):
                # A click may leave the page, so the page before it counts as well.
                used.update((route, _same(target)) for route in {at.get(n, ""), at.get(n - 1, "")} if route)
    controls: dict[tuple[str, str], str] = {}
    for p in facts.pages:
        fields = [c for f in p.forms for c in [*f.fields, *([f.submit] if f.submit else [])]]
        for c in [*fields, *p.controls]:
            controls.setdefault((p.route, _same(c.target)), f"{c.name or c.field_name or c.kind} on {p.route}")
    states = {p.key: p.route for p in facts.bundle.pages}
    known_moves = [(states[t.from_key], states[t.to_key]) for t in facts.bundle.transitions
                   if t.from_key in states and t.to_key in states and states[t.from_key] != states[t.to_key]]
    often = Counter(controls.values())
    names = {k: f"{label} (control {n + 1})" if often[label] > 1 else label for n, (k, label) in enumerate(controls.items())}
    done_flows = {w.subject for w in flows if any(_sent(w, spec, result) for spec, result in runs)}
    return {
        "pages": _part(seen, (p.route for p in facts.pages)),
        "controls": _part((names[k] for k in used if k in names), names.values()),
        "rules": _part((rules[k] for k in rule_keys if k in rules), rules.values()),
        "transitions": _part((f"{a} → {b}" for a, b in moves), (f"{a} → {b}" for a, b in known_moves)),
        "workflows": _part((_name(w) for w in flows if w.subject in done_flows), (_name(w) for w in flows)),
        "note": "Only scenarios that passed or failed count. What discovery did not find is not in these numbers.",
    }


def _sent(w: Workflow, spec: ScenarioSpec, result: dict[str, Any] | None) -> bool:
    """The scenario used the button that sends the form, on the page of this workflow."""
    wanted, page = _same(w.form.submit.target), normalize(w.page.route)
    status = {s.get("index"): s for s in (result or {}).get("steps", [])}
    for n, step in enumerate(spec.steps):
        target = getattr(step.do, "target", None)
        if isinstance(target, Target) and _same(target) == wanted and status.get(n, {}).get("status") in ("passed", "failed"):
            before = [s.do.url for s in spec.steps[:n] if s.do.action == "navigate"]
            if any(normalize(urlsplit(u).path) == page for u in before[-1:]) or normalize(urlsplit(status.get(n - 1, {}).get("url") or "").path) == page:
                return True
    return False
