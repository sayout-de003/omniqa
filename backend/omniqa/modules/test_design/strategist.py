"""A model proposes risky situations in a fixed vocabulary: ids of pages, controls and API operations, and names of records
that the scenario created itself. Ordinary code writes the requests, so the model cannot invent an address or a locator, and
every check it writes stays `heuristic`."""

import json
import re
from typing import Any, Literal

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory
from omniqa_contracts.expressions import InvalidExpression, parse_expression
from omniqa_contracts.outside import moves_money, removes_data, sends_message
from omniqa_contracts.scenario import (
    Click,
    Conditions,
    Fault,
    Fill,
    GoBack,
    Reload,
    ScenarioSpec,
    Select,
    SetChecked,
    Step,
    UseSession,
)
from pydantic import Field, ValidationError

from ...agents.contracts import _DATA_RULE, AgentContract, Out
from ..knowledge_graph.paths import area
from ..scenarios.build import check, go, login, no_5xx, slug, spec
from ..scenarios.generators import GUEST
from ..scenarios.openapi import Op
from ..scenarios.proposals import Inventory
from .model import Api, Made, Maker, NotPossible, fields_of
from .rules import together

_NAME = re.compile(r"[a-z][a-z0-9_]{0,30}")
_UI = {"click", "fill", "select", "check"}
_BROWSER = _UI | {"open_page", "reload", "go_back", "second_visitor", "second_tab", "first_visitor", "go_offline", "go_online", "fail_next_save",
                  "lose_next_answer"}


class StrategyStep(Out):
    title: str = Field(max_length=200)
    action: Literal["open_page", "click", "fill", "select", "check", "reload", "go_back", "second_visitor", "second_tab", "first_visitor",
                    "go_offline", "go_online", "fail_next_save", "lose_next_answer", "create_record", "call_api", "call_twice_at_once",
                    "call_two_at_once", "remember"]
    ref: str = Field(description="Page id (p1), control id (c12) or operation id (a3). For create_record an operation that says creates")
    other_ref: str = Field(description="Second operation id for call_two_at_once, else empty")
    record: str = Field(max_length=31, description="create_record: a new short name. Otherwise the name of the record it is about, or empty")
    values: str = Field(max_length=2000, description="JSON object with the body fields that matter. Valid values are filled in for all others. Or empty")
    value: str = Field(max_length=2000, description="Text to fill, option, role of second_visitor, or the field to remember. Else empty")
    variable: str = Field(max_length=31, description="remember: a new name for the number. Else empty")


class StrategyCheck(Out):
    after_step: int = Field(description="0-based index of a step")
    kind: Literal["text_visible", "text_absent", "control_visible", "field_invalid", "no_server_error", "refused", "accepted",
                  "at_most_one_accepted", "field_equals", "compare"]
    ref: str = Field(description="Control id for control_visible and field_invalid, record name for field_equals, else empty")
    field: str = Field(max_length=100, description="Field of the record for field_equals, else empty")
    value: str = Field(max_length=500, description="Text or value, or for compare an expression over remembered names: after == before - 1")


class ProposedStrategy(Out):
    slug: str = Field(max_length=80, description="Short kebab-case name, unique in this reply")
    title: str = Field(max_length=200)
    hypothesis: str = Field(max_length=500, description="What may be wrong, in one sentence")
    technique: Literal["state_transition", "boundary", "repeated_request", "simultaneous_requests", "lost_update", "stale_tab", "interruption",
                       "ownership", "calculation", "contradiction", "unusual_order", "resource_limit"]
    category: TestCategory
    risk: S
    role: str = Field(description="One of the given roles, or guest")
    rules: list[str] = Field(max_length=5, description="Ids of the rules that it tests")
    steps: list[StrategyStep] = Field(min_length=1, max_length=20)
    checks: list[StrategyCheck] = Field(min_length=1, max_length=15)


class Strategies(Out):
    scenarios: list[ProposedStrategy] = Field(max_length=10)


STRATEGIST = AgentContract(
    "strategist", Strategies, "reasoning",
    "You are a senior test strategist. You get the business rules, state machines, known risks, pages and API operations of an "
    "application, and the titles of the tests that exist. Find situations in which a business rule breaks although every single "
    "screen works: rules that contradict each other, steps in an unexpected order, two people at once, a limit that is used up in "
    "parts, something repeated after a lost answer, work on something that was cancelled. Do not repeat what exists. Use only the "
    "given ids. Create every record that you use, with create_record. Numbers have to be read with remember before and after "
    "the action, and compared. Put {{unique}} in text you create. Each scenario needs a check that fails when the hypothesis is "
    "true and passes in a correct application. Return no scenario when you have nothing useful. " + _DATA_RULE,
    ("rules", "state_machines", "risks", "focus", "pages", "roles", "features", "operations", "existing"), 110_000, 32_000, 600, 2, "runs:execute",
)


class Toolbox(Inventory):
    """The inventory of the scenario agent, with API operations and rules by id."""

    def __init__(self, api: Api, rules: list[Any], areas: set[str] | None = None):
        super().__init__(api.facts)
        self.api = api
        self.rules = {f"r{n + 1}": r for n, r in enumerate(rules[:80])}
        creating = {id(r.create): r for r in api.resources.values()}
        offered = [o for o in api.ops.values() if not sends_message(o.method, o.path) and not moves_money(o.method, o.path) and (
            id(o) in creating or "{" in o.path) and (areas is None or area(o.path)[0] in areas) and (api.may_delete or not removes_data(o.method, o.path))]
        self.ops: dict[str, Op] = {f"a{n + 1}": o for n, o in enumerate(offered[:80])}
        self.creates = {k: creating[id(o)] for k, o in self.ops.items() if id(o) in creating}
        self.context["operations"] = [{
            "id": k, "operation": o.name, "creates": self.creates[k].entity if k in self.creates else "", "body": sorted(fields_of(o))[:30],
            "record_fields": sorted(self.creates[k].shown or {})[:30] if k in self.creates else []} for k, o in self.ops.items()]
        if areas is not None:
            kept = {k for k, p in self.pages.items() if area(p.route)[0] in areas}
            self.context["pages"] = [p for p in self.context["pages"] if p["id"] in kept]

    def strategy(self, x: ProposedStrategy) -> ScenarioSpec | None:
        """None when the proposal refers to something that does not exist, or cannot be built."""
        if x.role not in self.roles or any(not 0 <= c.after_step < len(x.steps) for c in x.checks):
            return None
        try:
            return _Translation(self, x).spec()
        except (KeyError, ValidationError, NotPossible, InvalidExpression, ValueError, TypeError):
            return None

    def strategies(self, reply: Strategies) -> list[ScenarioSpec]:
        return [s for x in reply.scenarios if (s := self.strategy(x))]


class _Translation:
    def __init__(self, box: Toolbox, x: ProposedStrategy):
        self.box, self.x = box, x
        self.browser = any(s.action in _BROWSER for s in x.steps)
        self.role = None if x.role == GUEST else x.role
        self.maker = Maker(box.api)
        self.records: dict[str, Made] = {}
        self.variables: set[str] = set()
        self.home, self.deletes, self.sessions = "", False, 0

    def spec(self) -> ScenarioSpec:
        m, x = self.maker, self.x
        if self.browser:
            m.add(login(self.role))
        for i, s in enumerate(x.steps):
            self._step(s)
            # field_equals reads the record again, so it comes after the checks of the step's own answer.
            for c in sorted((c for c in x.checks if c.after_step == i), key=lambda c: c.kind == "field_equals"):
                self._check(c)
        sent = [r for s in m.steps for r in ([s.do] if s.do.action == "http_request" else getattr(s.do, "requests", []))]
        writes = any(r.method != "GET" for r in sent) or any(s.action in _UI for s in x.steps)
        made = spec(f"llm.design.{self.home or 'home'}.{slug(x.slug)}", x.title, x.category, m.steps, adapter="browser" if self.browser else "api",
                    cleanup=m.cleanup[:10], objective=x.hypothesis, hypothesis=x.hypothesis, technique=x.technique, feature_key=self.home or None,
                    user_role=self.role or (None if self.browser else m.role), risk=x.risk, priority=2 if x.risk in (S.CRITICAL, S.HIGH) else 3,
                    mutates_state=writes, destructive=self.deletes or any(r.method == "DELETE" for r in sent),
                    rule_keys=[self.box.rules[r].key for r in x.rules if r in self.box.rules])
        for s in made.steps:
            for a in s.assertions:
                if a.kind != "no_server_error":
                    a.oracle = "heuristic"
        return made

    def _values(self, s: StrategyStep) -> dict[str, Any]:
        found = json.loads(s.values) if s.values.strip() else {}
        if not isinstance(found, dict):
            raise NotPossible("the body is not an object")
        return found

    def _op(self, ref: str) -> Op:
        op = self.box.ops[ref]
        self.home = self.home or area(op.path)[0]
        self.deletes = self.deletes or removes_data(op.method, op.path)
        return op

    def _checked(self, op: Op, values: dict[str, Any]) -> dict[str, Any]:
        """Only fields that the operation has. Otherwise the test would quietly do something else than it says."""
        if set(values) - set(fields_of(op)):
            raise NotPossible("unknown field")
        return values

    def _step(self, s: StrategyStep) -> None:
        m, box = self.maker, self.box
        if s.action == "open_page":
            page = box.pages[s.ref]
            self.home = self.home or area(page.route)[0]
            url = page.url
            if s.record and page.route.count("{") == 1:
                url = re.sub(r"\{[^}]+\}", self.records[s.record].id, page.route)
            m.add(go(url, title=s.title))
        elif s.action in _UI:
            control = box.controls[s.ref][0]
            self.deletes = self.deletes or control.destructive_hint
            t = control.target
            m.add(Step(title=s.title, do={"click": lambda: Click(target=t), "fill": lambda: Fill(target=t, value=s.value),
                                          "select": lambda: Select(target=t, value=s.value), "check": lambda: SetChecked(target=t)}[s.action]()))
        elif s.action in ("second_visitor", "second_tab", "first_visitor"):
            if s.action == "second_visitor" and s.value and s.value not in box.roles:
                raise NotPossible("unknown role")
            m.add(Step(title=s.title, do=UseSession(name="main") if s.action == "first_visitor" else UseSession(name="tab", same_user_tab=True)
                       if s.action == "second_tab" else UseSession(name="second", role=None if s.value in ("", GUEST) else s.value)))
        elif s.action in ("go_offline", "go_online"):
            m.add(Step(title=s.title, do=Conditions(network="offline" if s.action == "go_offline" else "normal")))
        elif s.action in ("fail_next_save", "lose_next_answer"):
            m.add(Step(title=s.title, do=Fault(url_pattern="/", method="POST", answer="error_500" if s.action == "fail_next_save" else "after_send")))
        elif s.action in ("reload", "go_back"):
            m.add(Step(title=s.title, do=Reload() if s.action == "reload" else GoBack()))
        elif s.action == "create_record":
            if not _NAME.fullmatch(s.record) or s.record in self.records:
                raise NotPossible("a record needs a new name")
            r = box.creates[s.ref]
            self.records[s.record] = m.create(r, self._checked(self._op(s.ref), self._values(s)), list(self.records.values()))
        elif s.action == "remember":
            made = self.records[s.record]
            shown = made.resource.field_of(s.value)
            if shown is None or made.resource.shown is None or not _NAME.fullmatch(s.variable):
                raise NotPossible("the record does not show this field")
            m.read(made, s.title, setup=True)
            m.add(m.note(s.variable, made.resource.prefix + shown))
            self.variables.add(s.variable)
        else:
            made, op = self.records[s.record], self._op(s.ref)
            values = self._checked(op, self._values(s))
            if s.action == "call_api":
                m.act(made, op, s.title, values=values)
            else:
                second = self._op(s.other_ref) if s.action == "call_two_at_once" else op
                m.add(together(s.title, [m.action(made, op, "", values=values), m.action(made, second, "", values=values if second is op else None)]))

    def _check(self, c: StrategyCheck) -> None:
        m, last, risk = self.maker, self.maker.steps[-1], self.x.risk
        many = last.do.action == "together"
        text = f"{self.x.title}: {c.kind.replace('_', ' ')}"
        if c.kind in ("refused", "accepted", "at_most_one_accepted") and last.do.action not in ("http_request", "together"):
            raise NotPossible("no request was sent")
        if c.kind == "field_equals":
            made = self.records[c.ref]
            shown = made.resource.field_of(c.field)
            if shown is None or made.resource.shown is None:
                raise NotPossible("the record does not show this field")
            m.read(made, f"Read {c.field}", check("json_path", text, severity=risk, expression=made.resource.prefix + shown, op="eq", value=c.value))
        elif c.kind == "compare":
            parse_expression(c.value, self.variables)
            last.assertions.append(check("expression", text, severity=risk, expression=c.value))
        elif c.kind in ("control_visible", "field_invalid"):
            kind = "element_visible" if c.kind == "control_visible" else c.kind
            last.assertions.append(check(kind, text, severity=risk, target=self.box.controls[c.ref][0].target))
        elif c.kind in ("text_visible", "text_absent"):
            if not c.value.strip():
                raise NotPossible("no text to look for")
            last.assertions.append(check(c.kind, text, severity=risk, value=c.value))
        elif c.kind == "no_server_error":
            last.assertions.append(no_5xx())
        elif c.kind == "at_most_one_accepted" or many:
            number, op = (1, "lte") if c.kind == "at_most_one_accepted" else (0, "eq") if c.kind == "refused" else (2, "eq")
            last.assertions.append(check("count_success", text, severity=risk, op=op, number=number))
        else:
            last.assertions.append(check("http_status", text, severity=risk, op="gte" if c.kind == "refused" else "lt", number=400))
