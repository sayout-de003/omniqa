"""Sequences of API calls. A plan is made without looking at any answer, so one seed always gives the same plans."""

from dataclasses import dataclass, field, replace
from random import Random
from typing import Any, Literal

from omniqa_contracts.naming import entity_name, field_name
from omniqa_contracts.quality import ApiAction, IdempotencyRule, StatefulInput, UniqueRule

from .values import Values, broken, merge


@dataclass(frozen=True)
class Call:
    uid: int
    action: ApiAction
    body: Any = None
    refs: dict[str, int] = field(default_factory=dict)  # kind of value -> uid of the call that gives it
    twice: Literal["", "again", "together"] = ""


Plan = list[Call]


def operation(text: str) -> str:
    """'post /orders/{id}/pay' and 'POST /orders/{order_id}/pay' are one operation."""
    method, _, path = text.strip().partition(" ")
    parts = ["{}" if p[:1] in "{:<[" else p for p in path.split("?")[0].split("/") if p]
    return f"{method.upper()} /{'/'.join(parts)}"


def of_action(a: ApiAction) -> str:
    return operation(f"{a.method} {a.path}")


def same_operation(rule: str, a: ApiAction) -> bool:
    """A router in the source may not show the prefix it is mounted under, so the end of the path decides."""
    method, _, want = operation(rule).partition(" ")
    have = of_action(a).partition(" ")[2]
    return method == a.method and (have == want or (len(want) > 1 and have.endswith(want)))


class Planner:
    def __init__(self, task: StatefulInput):
        self.task = task
        self.random = Random(task.seed)
        self.values = Values(self.random)
        self.givers: dict[str, list[ApiAction]] = {}
        for a in task.actions:
            if a.method == "POST":
                for kind in a.gives:
                    self.givers.setdefault(kind, []).append(a)
        self.actions = [a for a in task.actions if self._possible(a, frozenset())]
        self.idempotent = [i.definition.operation for i in task.invariants if isinstance(i.definition, IdempotencyRule)]
        self.unique = {entity_name(i.definition.entity): {field_name(f) for f in i.definition.fields}
                       for i in task.invariants if isinstance(i.definition, UniqueRule)}
        self.calls: Plan = []

    def _possible(self, a: ApiAction, open_: frozenset[str]) -> bool:
        return all(k not in open_ and any(self._possible(g, open_ | {k}) for g in self.givers.get(k, [])) for k in a.needs)

    def sequence(self, index: int) -> Plan:
        """The first ones walk through the actions in order, so that every action is tried before any is repeated."""
        self.calls = []
        wanted = [a for a in self.actions if a.method != "GET"] or self.actions
        size = self.random.randint(2, self.task.max_steps)
        self._add(wanted[index % len(wanted)])
        while len(self.calls) < size:
            weights = [a.weight * (0.3 if a.gives and a.method == "POST" else 1) * (0.2 if a.method == "GET" else 1) for a in self.actions]
            self._add(self.random.choices(self.actions, weights)[0])
        return self.calls[: self.task.max_steps + 5]

    def _add(self, a: ApiAction, depth: int = 0) -> int:
        refs: dict[str, int] = {}
        for kind in reversed(a.needs):  # the innermost record knows its parents
            if kind not in refs:
                uid = self._giver(kind, a.role, depth)
                refs |= {k: u for k, u in self.calls[uid].refs.items() if k in a.needs and k not in refs}
                refs[kind] = uid
        call = Call(len(self.calls), a, self._body(a), refs, self._twice(a))
        self.calls.append(call)
        return call.uid

    def _giver(self, kind: str, role: str | None, depth: int) -> int:
        have = [c.uid for c in self.calls if kind in c.action.gives and c.action.method == "POST"]
        if have and (depth > 3 or self.random.random() < 0.9):
            return have[-1] if self.random.random() < 0.75 else self.random.choice(have)
        options = [g for g in self.givers[kind] if self._possible(g, frozenset({kind}))]
        return self._add(next((g for g in options if g.role == role), options[0]), depth + 1)

    def _body(self, a: ApiAction) -> Any:
        if a.json_schema is None:
            return dict(a.fixed_body) or None
        earlier = [c.body for c in self.calls if c.action.name == a.name and isinstance(c.body, dict)]
        body = merge(self.values.make(a.json_schema), a.fixed_body)
        if not isinstance(body, dict):
            return body
        unique = self.unique.get(entity_name(a.changes or ""), set())
        if earlier and unique and self.random.random() < 0.35:
            body |= {k: v for k, v in earlier[-1].items() if field_name(k) in unique}
        elif self.random.random() < 0.12:
            body = broken(a.json_schema, body, set(a.fixed_body), self.random)
        return body

    def _twice(self, a: ApiAction) -> Literal["", "again", "together"]:
        if a.method == "GET":
            return ""
        chance = self.random.random()
        if any(same_operation(o, a) for o in self.idempotent):
            return "again" if chance < 0.4 else "together" if chance < 0.6 and self.task.concurrent else ""
        return "together" if self.task.concurrent and chance < 0.12 else ""


# ---------------------------------------------------------------- making a plan shorter
def without(plan: Plan, uid: int) -> Plan:
    """The plan without this call and without every call that needs what it gave."""
    gone = {uid}
    for c in plan:
        if gone & set(c.refs.values()):
            gone.add(c.uid)
    return [c for c in plan if c.uid not in gone]


def simpler(plan: Plan) -> list[Plan]:
    """Shorter or plainer versions, the most promising first."""
    last = plan[-1].uid
    out = [p for c in reversed(plan[:-1]) if (p := without(plan, c.uid)) and p[-1].uid == last]
    # One after the other shows more than at one moment, and what follows no longer builds on the effect of the error.
    out += [[*plan[:i], replace(c, twice="again"), *plan[i + 1 :]] for i, c in enumerate(plan) if c.twice == "together"]
    for i, c in enumerate(plan):
        if c.twice:
            out.append([*plan[:i], replace(c, twice=""), *plan[i + 1 :]])
    for i, c in enumerate(plan):
        required = set((c.action.json_schema or {}).get("required") or []) | set(c.action.fixed_body)
        for name in [n for n in c.body if n not in required] if isinstance(c.body, dict) else []:
            out.append([*plan[:i], replace(c, body={k: v for k, v in c.body.items() if k != name}), *plan[i + 1 :]])
    return out
