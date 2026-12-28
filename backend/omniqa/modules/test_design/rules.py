"""Scenarios for one business rule each. Only a rule from the owner or the source may use the `specified` oracle."""

import re
from collections.abc import Iterator
from itertools import pairwise
from typing import Any

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.expressions import InvalidExpression, parse_expression, plain_names, tolerant
from omniqa_contracts.naming import entity_name, field_name
from omniqa_contracts.quality import (
    FormulaRule,
    IdempotencyRule,
    LimitRule,
    OwnershipRule,
    PermissionRule,
    RequiredRule,
    TransitionRule,
    UniqueRule,
)
from omniqa_contracts.scenario import ScenarioSpec, Step, Together

from ..scenarios.build import check, no_5xx, request, slug
from ..scenarios.openapi import Op
from ..scenarios.violations import core
from .model import Api, Known, Made, Maker, NotPossible, Resource, fields_of, last_word, past

ENDED = re.compile(r"cancel|refund|void|clos|archiv|reject|delet|expir|complet|terminat|revok", re.I)
FAR = 999_999_999


def refused(text: str, oracle: str, severity: S = S.HIGH) -> Any:
    return check("http_status", text, oracle, severity, op="gte", number=400)


def together(title: str, steps: list[Step], *checks: Any) -> Step:
    return Step(title=title, do=Together(requests=[s.do for s in steps]), assertions=list(checks))


def of_rule(api: Api, rule: Known) -> list[ScenarioSpec]:
    makers = {LimitRule: _limit, RequiredRule: _required, UniqueRule: _unique, FormulaRule: _formula, TransitionRule: _transitions,
              OwnershipRule: _ownership, PermissionRule: _permission, IdempotencyRule: _idempotent}
    make = makers.get(type(rule.definition))
    return list(make(api, rule, rule.definition)) if make else []


def attempt(out: list[ScenarioSpec], build: Any) -> None:
    """A scenario that the description does not support is left out; the others stay."""
    try:
        found = build()
    except NotPossible:
        return
    if found is not None:
        out.append(found)


# ---------------------------------------------------------------- limits and required fields
def _cases(d: LimitRule, whole: bool) -> list[tuple[str, float, bool]]:
    """(name, value, inside)"""
    step = 1 if whole or d.of == "length" else 0.01
    out = []
    for low, limit in ((True, d.minimum), (False, d.maximum)):
        if limit is None:
            continue
        side, out_, in_ = ("minimum", -step, step) if low else ("maximum", step, -step)
        out += [(f"beyond_{side}", limit + out_, False), (f"on_{side}", limit, not d.exclusive), (f"inside_{side}", limit + in_, True)]
    fits = lambda v: (d.minimum is None or v >= d.minimum) and (d.maximum is None or v <= d.maximum)  # noqa: E731
    return [(n, round(v, 4), ok) for n, v, ok in out if not ok or fits(v)]


def _value(d: LimitRule, number: float, whole: bool) -> Any:
    if d.of == "length":
        return "L" * int(number) if 0 <= number <= 20_000 else None
    return int(number) if whole or number == int(number) else number


def _limit(api: Api, rule: Known, d: LimitRule) -> Iterator[ScenarioSpec]:
    r = api.find(d.entity)
    out: list[ScenarioSpec] = []
    name = r.in_body(r.create, d.field) if r else None
    if r and name:
        whole = core(fields_of(r.create)[name])[0].get("type") == "integer"
        for case, number, inside in _cases(d, whole):
            value = _value(d, number, whole)
            if value is None:
                continue

            def build(case=case, value=value, inside=inside) -> ScenarioSpec:
                m = Maker(api)
                text = f"{d.entity} {d.field} {'accepts' if inside else 'refuses'} a value {case.replace('_', ' the ')}"
                fine = m.create(r)  # proves that only the value makes the difference
                body = m.body(r.create, [*fine.parents, *([fine.outer] if fine.outer else [])], {name: value})
                url = re.sub(r"\{[^}]+\}", fine.outer.id if fine.outer else "", r.create.url)
                verdict = (check("http_status", "A value inside the limit is accepted", severity=S.MEDIUM, op="lt", number=400) if inside
                           else refused("A value outside the limit is refused", rule.oracle))
                m.add(request("POST", url, f"Send {d.field} = {str(value)[:30]}", no_5xx(), verdict, json_body=body, auth_role=fine.role))
                return m.build(f"{rule.key}.{case}", text, T.BOUNDARY, r.create, "boundary", f"The limit of {d.field} may be off by one or not checked.",
                               rule, priority=2 if not inside else 3, risk=S.HIGH if not inside else S.MEDIUM)

            attempt(out, build)
        beyond = next(((c, _value(d, n, whole)) for c, n, ok in _cases(d, whole) if not ok), None)
        shown = r.field_of(d.field)
        if beyond and beyond[1] is not None and r.change and r.in_body(r.change, d.field) and r.read and shown and r.shown is not None:

            def later() -> ScenarioSpec:
                m = Maker(api)
                fine = m.create(r)
                m.act(fine, r.change, f"Change {d.field} to {str(beyond[1])[:30]}", no_5xx(), values={name: beyond[1]})
                m.read(fine, "Read it", check("json_path", f"{d.field} is not the refused value", rule.oracle, S.HIGH,
                                              expression=r.prefix + shown + (".length" if d.of == "length" else ""), op="ne",
                                              value=len(beyond[1]) if d.of == "length" else beyond[1]))
                return m.build(f"{rule.key}.change", f"{d.entity} {d.field} stays inside its limit when it is changed", T.BOUNDARY, r.change,
                               "boundary", "The limit may be checked only when the record is created.", rule)

            attempt(out, later)
    if d.max_expression and d.of == "value":
        out += _against_other(api, rule, d)
    yield from out


def _against_other(api: Api, rule: Known, d: LimitRule) -> list[ScenarioSpec]:
    """A field that may not be larger than one of another record, such as a refund and its order."""
    out: list[ScenarioSpec] = []
    owner, _, amount = d.max_expression.strip().rpartition(".")
    base = api.find(owner or d.entity)
    if base is None or base.read is None or not re.fullmatch(r"[\w.]+", d.max_expression.strip()):
        return out
    top = base.field_of(amount)
    item = base.read.path.rstrip("/")
    op = next((o for o in api.ops.values() if o.method == "POST" and o.path.startswith(item + "/") and base.in_body(o, d.field)), None)
    if op is None or top is None:
        return out
    name = base.in_body(op, d.field)

    def far() -> ScenarioSpec:
        m = Maker(api)
        r = m.create(base)
        m.read(r, "Read the limit", setup=True)
        m.add(m.note("limit", base.prefix + top))
        m.act(r, op, f"Send {d.field} = {FAR}, far above {amount}", no_5xx(), refused("The amount is refused", rule.oracle), values={name: FAR})
        return m.build(f"{rule.key}.far_above", f"{d.field} cannot be larger than {d.max_expression}", T.BUSINESS_LOGIC, op, "boundary",
                       f"The value may not be compared with {d.max_expression}.", rule, risk=S.CRITICAL)

    def twice() -> ScenarioSpec:
        m = Maker(api)
        r = m.create(base)
        m.read(r, "Read the limit", setup=True)
        m.add(m.note("limit", base.prefix + top), Step(title="The limit is not zero", setup=True, do=m.note("again", base.prefix + top).do,
                                                       assertions=[check("expression", "There is something to use up", expression="limit > 0")]))
        send = {name: "{{vars.limit}}"}
        m.act(r, op, "Use the whole amount", values=send, setup=True)
        m.act(r, op, "Use the whole amount again", no_5xx(), refused("Nothing is left, so it is refused", "heuristic"), values=send)
        return m.build(f"{rule.key}.used_twice", f"{d.max_expression} cannot be used up twice", T.BUSINESS_LOGIC, op, "accumulated_limit",
                       "Each request may be checked on its own, without what was used before.", rule, risk=S.CRITICAL)

    attempt(out, far)
    attempt(out, twice)
    return out


def _required(api: Api, rule: Known, d: RequiredRule) -> Iterator[ScenarioSpec]:
    r = api.find(d.entity)
    name = r.in_body(r.create, d.field) if r else None
    out: list[ScenarioSpec] = []
    if not r or not name:
        return

    def build() -> ScenarioSpec:
        m = Maker(api)
        fine = m.create(r)
        url = re.sub(r"\{[^}]+\}", fine.outer.id if fine.outer else "", r.create.url)
        m.add(request("POST", url, f"Send the same without {d.field}", no_5xx(), refused(f"{d.field} is required", rule.oracle),
                      json_body=m.body(r.create, list(fine.parents), {name: ...}), auth_role=fine.role))
        return m.build(f"{rule.key}.missing", f"{d.entity} cannot be created without {d.field}", T.NEGATIVE, r.create, "required_field",
                       f"{d.field} may be checked only on the screen.", rule)

    attempt(out, build)
    yield from out


# ---------------------------------------------------------------- uniqueness and formulas
def _unique(api: Api, rule: Known, d: UniqueRule) -> Iterator[ScenarioSpec]:
    r = api.find(d.entity)
    names = [r.in_body(r.create, f) for f in d.fields] if r else []
    out: list[ScenarioSpec] = []
    if not r or not names or None in names:
        return

    def again() -> ScenarioSpec:
        m = Maker(api)
        first = m.create(r)
        body = m.body(r.create, list(first.parents), {n: first.body.get(n, ...) for n in names})
        m.add(request("POST", _create_url(first), "Create another one with the same value", no_5xx(),
                      refused("The duplicate is refused", rule.oracle), json_body=body, auth_role=first.role))
        return m.build(f"{rule.key}.duplicate", f"Two {d.entity} records cannot share {', '.join(d.fields)}", T.DATA_INTEGRITY, r.create,
                       "uniqueness", "A duplicate may be accepted.", rule)

    def at_once() -> ScenarioSpec:
        m = Maker(api)
        proof = m.create(r)
        one = m.body(r.create, list(proof.parents))
        two = m.body(r.create, list(proof.parents), {n: one.get(n, ...) for n in names})
        m.add(together("Create two with the same value at the same moment", [
            request("POST", _create_url(proof), "", json_body=b, auth_role=proof.role) for b in (one, two)],
            no_5xx(), check("count_success", "At most one of them is accepted", rule.oracle, S.HIGH, op="lte", number=1)))
        return m.build(f"{rule.key}.at_once", f"Simultaneous requests cannot create two {d.entity} records with the same {', '.join(d.fields)}",
                       T.CONCURRENCY, r.create, "simultaneous_requests", "The check may read before the other request has written.", rule)

    attempt(out, again)
    attempt(out, at_once)
    yield from out


def _create_url(m: Made) -> str:
    return re.sub(r"\{[^}]+\}", m.outer.id if m.outer else "", m.resource.create.url)


def _formula(api: Api, rule: Known, d: FormulaRule) -> Iterator[ScenarioSpec]:
    r = api.find(d.entity)
    if r is None or r.read is None or r.shown is None:
        return
    try:
        text = plain_names(d.expression)
        names = {n: r.field_of(n.removeprefix(f"{entity_name(d.entity)}__")) for n in parse_expression(text).names}
        text = tolerant(text)
    except InvalidExpression:
        return
    if None in names.values():
        return
    out: list[ScenarioSpec] = []
    holds = check("expression", d.expression, rule.oracle, S.HIGH, expression=text)
    telling = {n: _telling(n, p) for n, p in fields_of(r.create).items() if _telling(n, p) is not None}

    def look(m: Maker, made: Made) -> None:
        m.read(made, "Read the calculated values", setup=True)
        m.add(*[m.note(var, r.prefix + key) for var, key in names.items()])
        m.steps[-1].assertions.append(holds)

    def new() -> ScenarioSpec:
        m = Maker(api)
        look(m, m.create(r, telling))
        return m.build(f"{rule.key}.new", f"{d.entity}: {d.expression}", T.BUSINESS_LOGIC, r.create, "calculation",
                       "The calculation may be wrong for ordinary values.", rule)

    def changed() -> ScenarioSpec | None:
        name = next((n for n in fields_of(r.change) if n in telling), None) if r.change else None
        if name is None:
            return None
        m = Maker(api)
        made = m.create(r, telling)
        m.act(made, r.change, f"Change {name}", values={name: telling[name] + 2}, setup=True)
        look(m, made)
        return m.build(f"{rule.key}.changed", f"{d.entity}: {d.expression}, also after a change", T.BUSINESS_LOGIC, r.change, "calculation",
                       "A total may not be calculated again after a change.", rule)

    attempt(out, new)
    attempt(out, changed)
    yield from out


def _telling(name: str, schema: Any) -> Any:
    """1 hides errors: 1 * 1 = 1. None when the field takes no such number."""
    s = core(schema)[0]
    if s.get("type") not in ("integer", "number") or field_name(name).endswith("_id"):
        return None
    for v in (3, 2, 7, 10) if s["type"] == "integer" else (19.95, 7.5, 0.35, 3):
        if s.get("minimum", v) <= v <= s.get("maximum", v) and not isinstance(s.get("exclusiveMaximum"), int | float):
            return v
    return None


# ---------------------------------------------------------------- state machines
class Machine:
    def __init__(self, api: Api, r: Resource, d: TransitionRule):
        self.api, self.r, self.d = api, r, d
        self.field = r.prefix + (r.field_of(d.field) or d.field)
        self.edges = {(c.source, c.to): (op, values) for c in d.allowed if (found := self.operation(c.to, c.via)) for op, values in [found]}
        self.allowed = {(c.source, c.to) for c in d.allowed}
        entered = {to for _, to in self.allowed}
        start = d.initial or [s for s in d.states if s not in entered]
        self.start = start[0] if len(start) == 1 else None

    def operation(self, to: str, via: str = "") -> tuple[Op, dict[str, Any]] | None:
        """How the API brings a record into a state: the stated operation, an action named like it, or a change of the field."""
        op = self.api.operation(via) if via else None
        if op is None:
            op = next((o for o in self.r.actions if to.lower().replace("-", "_") in past(last_word(o.path).lower().replace("-", "_"))), None)
        if op is not None and re.search(r"\{[^}]+\}", op.path):
            name = self.r.in_body(op, self.d.field)
            return op, {name: to} if name else {}
        name = self.r.in_body(self.r.change, self.d.field)
        return (self.r.change, {name: to}) if self.r.change and name else None

    def path(self, state: str) -> list[tuple[str, str]] | None:
        """The shortest way from a new record to this state."""
        ways: dict[str, list[tuple[str, str]]] = {self.start: []} if self.start else {}
        queue = list(ways)
        for s in queue:
            for edge in self.edges:
                if edge[0] == s and edge[1] not in ways:
                    ways[edge[1]] = [*ways[s], edge]
                    queue.append(edge[1])
        return ways.get(state)

    def is_(self, state: str, oracle: str = "heuristic") -> Any:
        return check("json_path", f"{self.d.field} is {state}", oracle, S.HIGH, expression=self.field, op="eq", value=state)

    def reach(self, m: Maker, state: str) -> Made:
        way = self.path(state)
        if way is None:
            raise NotPossible(f"nothing leads to {state}")
        made = m.create(self.r)
        m.read(made, f"It starts as {self.start}", self.is_(self.start), setup=True)
        for edge in way:
            op, values = self.edges[edge]
            m.act(made, op, f"Bring it to {edge[1]}", values=values, setup=True)
        if way:
            m.read(made, f"It is {state} now", self.is_(state), setup=True)
        return made


def _transitions(api: Api, rule: Known, d: TransitionRule) -> Iterator[ScenarioSpec]:
    r = api.find(d.entity)
    if r is None or r.read is None or r.field_of(d.field) is None:
        return
    machine, out = Machine(api, r, d), []
    for (source, to), (op, values) in list(machine.edges.items())[:8]:

        def allowed(source=source, to=to, op=op, values=values) -> ScenarioSpec:
            m = Maker(api)
            made = machine.reach(m, source)
            m.act(made, op, f"{source} → {to}", no_5xx(), check("http_status", "The change is accepted", op="lt", number=400), values=values)
            m.read(made, "Read the state", machine.is_(to, rule.oracle))
            return m.build(f"{rule.key}.{slug(source)}-to-{slug(to)}", f"{d.entity} can go from {source} to {to}", T.WORKFLOW, op, "state_transition",
                           f"The step from {source} to {to} may not be saved.", rule)

        def repeated(source=source, to=to, op=op, values=values) -> ScenarioSpec | None:
            m = Maker(api)
            made = machine.reach(m, source)
            m.act(made, op, f"{source} → {to}", values=values, setup=True)
            watched = [made, *made.parents]
            first = m.watch(watched, "first")
            m.act(made, op, "The same once more", no_5xx(), values=values)
            second = m.watch(watched, "second")
            if not first:
                m.read(made, "Read the state", machine.is_(to))
            else:
                m.steps[-1].assertions += [check("expression", f"{n} changes only once", severity=S.HIGH, expression=f"{second[n]} == {first[n]}")
                                           for n in first]
            return m.build(f"{rule.key}.{slug(to)}-twice", f"{d.entity}: bringing it to {to} twice has the effect of once", T.BUSINESS_LOGIC, op,
                           "repeated_transition", "The effect of the step may happen again.", rule)

        attempt(out, allowed)
        if not any(a == to and machine.edges[a, b][0] is op for a, b in machine.edges):
            attempt(out, repeated)
    out += _forbidden(api, rule, d, machine)
    out += _conflict(api, rule, d, machine)
    yield from out


def _forbidden(api: Api, rule: Known, d: TransitionRule, machine: Machine) -> list[ScenarioSpec]:
    out: list[ScenarioSpec] = []
    ways = {to: found for to in d.states if (found := next((machine.edges[e] for e in machine.edges if e[1] == to), None) or machine.operation(to))}
    leaving = {a for a, _ in machine.allowed}
    pairs = [(s, t) for s in d.states for t in ways if s != t and (s, t) not in machine.allowed and machine.path(s) is not None]
    pairs.sort(key=lambda p: (not ENDED.search(p[0]), p[0] in leaving, len(machine.path(p[0]))))
    for source, to in pairs:
        op, values = ways[to]
        same_op = any(a == source and machine.edges[a, b][0] is op and not values for a, b in machine.edges)
        # Without a complete list a missing arrow may just be unknown. Only leaving an end state is suspicious then.
        if same_op or (not d.complete and (source in leaving or not ENDED.search(source))):
            continue
        oracle = rule.oracle if d.complete else "heuristic"

        def build(source=source, to=to, op=op, values=values, oracle=oracle) -> ScenarioSpec:
            m = Maker(api)
            made = machine.reach(m, source)
            m.act(made, op, f"Try {source} → {to}", no_5xx(), values=values)
            m.read(made, "Read the state", check("json_path", f"{d.field} does not become {to}", oracle, S.HIGH, expression=machine.field, op="ne", value=to))
            return m.build(f"{rule.key}.not-{slug(source)}-to-{slug(to)}", f"{d.entity} cannot go from {source} to {to}", T.BUSINESS_LOGIC, op,
                           "forbidden_transition", f"The step may not look at the state {source} first.", rule, risk=S.CRITICAL if ENDED.search(source) else S.HIGH)

        attempt(out, build)
        if len(out) >= 8:
            break
    return out


def _conflict(api: Api, rule: Known, d: TransitionRule, machine: Machine) -> list[ScenarioSpec]:
    """Two different steps from one state at the same moment: only one of them can be right."""
    out: list[ScenarioSpec] = []
    by_source: dict[str, list[str]] = {}
    for a, b in machine.edges:
        by_source.setdefault(a, []).append(b)
    for source, targets in by_source.items():
        for one, two in pairwise(targets):
            if (one, two) in machine.allowed or (two, one) in machine.allowed or not d.complete:
                continue

            def build(source=source, one=one, two=two) -> ScenarioSpec:
                m = Maker(api)
                made = machine.reach(m, source)
                m.add(together(f"{one} and {two} at the same moment", [m.action(made, machine.edges[source, t][0], "", values=machine.edges[source, t][1])
                                                                     for t in (one, two)],
                               no_5xx(), check("count_success", "Only one of them is accepted", severity=S.HIGH, op="lte", number=1)))
                return m.build(f"{rule.key}.{slug(one)}-and-{slug(two)}", f"{d.entity} cannot become {one} and {two} at the same moment",
                               T.CONCURRENCY, machine.edges[source, one][0], "simultaneous_transitions", "Both steps may read the old state.", rule)

            attempt(out, build)
    return out[:2]


# ---------------------------------------------------------------- who may do it, and how often
def _ownership(api: Api, rule: Known, d: OwnershipRule) -> Iterator[ScenarioSpec]:
    r = api.find(d.entity)
    if r is None or r.read is None or len(api.ordinary) < 2:
        return
    owner, other = api.ordinary[:2]
    stated = [o for x in d.routes if (o := api.operation(x))]
    ops = stated or [o for o in (r.read, r.change, r.delete) if o]
    out: list[ScenarioSpec] = []
    for op in [o for o in ops if re.search(r"\{[^}]+\}", o.path)][:5]:

        def build(op=op) -> ScenarioSpec:
            m = Maker(api)
            made = m.create(r, role=owner)
            m.read(made, "Its owner can read it", setup=True)
            m.act(made, op, f"{other} tries {op.name}", no_5xx(), refused("Another user is refused", rule.oracle, S.CRITICAL), role=other)
            return m.build(f"{rule.key}.{slug(op.name)}", f"{op.name} refuses a record that belongs to someone else", T.AUTHORIZATION, op, "ownership",
                           "The application may check that someone is signed in, but not who.", rule, risk=S.CRITICAL)

        attempt(out, build)
    yield from out


def _permission(api: Api, rule: Known, d: PermissionRule) -> Iterator[ScenarioSpec]:
    op = api.operation(d.operation)
    allowed = {r.casefold() for r in d.roles}
    trusted = next((r for r in api.facts.roles if r.casefold() in allowed), None)
    if op is None or trusted is None:  # the names of the rule and of the test accounts do not meet
        return
    r = next((x for x in api.resources.values() if op.path.startswith(x.path + "/{")), None)
    out: list[ScenarioSpec] = []
    others = [x for x in api.facts.roles if x.casefold() not in allowed][:3] + ([] if allowed & {"guest", "anonymous", "everyone"} else [None])
    for who in others:
        name = who or "a visitor who is signed out"

        def build(who=who, name=name) -> ScenarioSpec:
            m = Maker(api)
            verdicts = (no_5xx(), refused(f"{name} is refused", rule.oracle, S.CRITICAL))
            works = check("http_status", f"{trusted} may do it", op="lt", number=400)
            if "{" in op.path:
                if r is None:
                    raise NotPossible("nothing creates the record")
                made = m.create(r)
                m.act(made, op, f"{name} tries it", *verdicts, role=who)
                if op.method != "DELETE":
                    m.act(made, op, f"{trusted} does the same", works, role=trusted, setup=True)
            else:
                parents: list[Made] = []
                body = m.body(op, parents)
                m.add(request(op.method, op.url, f"{name} tries it", *verdicts, json_body=body, query=op.query(), auth_role=who))
                m.ready(request(op.method, op.url, f"{trusted} does the same", json_body=body, query=op.query(), auth_role=trusted))
            m.role = m.role or trusted
            built = m.build(f"{rule.key}.{slug(who or 'guest')}", f"{op.name} is refused for {name}", T.AUTHORIZATION, op, "permission",
                            "The button may be hidden while the request still works.", rule, risk=S.CRITICAL)
            return built.model_copy(update={"mutates_state": op.method != "GET" or len(m.steps) > 2})

        attempt(out, build)
    yield from out


def _idempotent(api: Api, rule: Known, d: IdempotencyRule) -> Iterator[ScenarioSpec]:
    op = api.operation(d.operation)
    r = next((x for x in api.resources.values() if op and (op is x.create or op.path.startswith(x.path + "/{"))), None)
    out: list[ScenarioSpec] = []
    if op is None or r is None or op.method == "GET":
        return

    def build() -> ScenarioSpec:
        m = Maker(api)
        made = m.create(r)
        if op is not r.create:
            m.act(made, op, "Do it once", setup=True)
        watched = [made, *made.parents]
        first = m.watch(watched, "first")
        if not first:
            raise NotPossible("no effect can be observed")
        if op is r.create:
            m.add(request("POST", _create_url(made), "Send the same request again", no_5xx(), json_body=made.body, auth_role=made.role))
        else:
            m.act(made, op, "Do it again", no_5xx())
        second = m.watch(watched, "second")
        m.steps[-1].assertions += [check("expression", f"{n} changes only once", rule.oracle, S.HIGH, expression=f"{second[n]} == {first[n]}") for n in first]
        return m.build(f"{rule.key}.again", f"{op.name} done twice has the effect of once", T.RELIABILITY, op, "repeated_request",
                       "The effect may happen again.", rule)

    attempt(out, build)
    yield from out
