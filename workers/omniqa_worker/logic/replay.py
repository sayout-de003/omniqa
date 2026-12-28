"""Turns the shortest violating sequence into a scenario that the ordinary API engine can run on its own."""

import re
from typing import Any

from omniqa_contracts.enums import EvidenceType, Severity, TestCategory
from omniqa_contracts.naming import resource
from omniqa_contracts.quality import ApiAction, StatefulInput
from omniqa_contracts.scenario import Assertion, Extract, HttpRequest, ScenarioSpec, Step

from .engine import Breach, Trace, parent_path
from .plan import Call, Plan
from .values import fill


def variable(uid: int, kind: str) -> str:
    return re.sub(r"\W", "_", f"{kind}_{uid}")


class Builder:
    def __init__(self, task: StatefulInput, plan: Plan, breach: Breach, trace: Trace, may_delete: bool):
        self.task, self.plan, self.breach, self.trace, self.may_delete = task, plan, breach, trace, may_delete
        self.calls = {c.uid: c for c in plan}
        self.oracle = "specified" if breach.binding else "heuristic"
        self.steps: list[Step] = []

    def check(self, kind: str, text: str, **kw: Any) -> Assertion:
        kw.setdefault("oracle", self.oracle)
        return Assertion(kind=kind, description=text, severity_if_failed=Severity.HIGH, **kw)

    def refs(self, c: Call) -> dict[str, str]:
        out: dict[str, str] = {}
        for kind, uid in c.refs.items():
            out = {**self.refs(self.calls[uid]), **out, kind: f"{{{{vars.{variable(uid, kind)}}}}}"}
        return out

    def request(self, a: ApiAction, known: dict[str, str], body: Any = None, at_once: bool = False) -> HttpRequest:
        path = re.sub(r"\{(\w+)\}", lambda m: known.get(m.group(1), m.group(0)), a.path)
        return HttpRequest(method=a.method, url=path, json_body=fill(body, known), auth_role=a.role,
                           repeat=2 if at_once else 1, concurrent=at_once)

    def call(self, c: Call, *checks: Assertion, setup: bool = False, title: str = "") -> None:
        self.steps.append(Step(title=title or c.action.name, do=self.request(c.action, self.refs(c), c.body, c.twice == "together"),
                               assertions=list(checks), setup=setup))

    def keep(self, c: Call) -> None:
        """Captures the ids that later steps use."""
        wanted = {kind for x in self.plan for kind, uid in x.refs.items() if uid == c.uid}
        shown = [self.breach.record, *[(u, k) for u, k, _ in self.breach.data.get("sources", {}).values()]]
        wanted |= {r[1] for r in shown if r and r[0] == c.uid}
        only_to_remove = set(c.action.gives if self.remover(c) else ()) - wanted
        for kind in sorted(wanted | only_to_remove):
            # A repaired application refuses the last request, so there is nothing to remove and no id. That must not block.
            self.steps.append(Step(title=f"Keep the {kind.replace('_', ' ')}", optional=kind in only_to_remove, do=Extract(
                var=variable(c.uid, kind), source="json", expression=c.action.gives[kind])))

    def remover(self, c: Call) -> ApiAction | None:
        kinds = set(c.action.gives) if c.action.method == "POST" and c.uid in self.trace.succeeded else set()
        return next((a for a in self.task.actions if a.method == "DELETE" and a.needs and a.needs[-1] in kinds
                     and a.role == c.action.role), None) if kinds and self.may_delete else None

    def read(self, record: tuple[int, str], title: str, *checks: Assertion, setup: bool = False) -> str:
        """Reads the record again. Returns the path to its fields inside the answer."""
        uid, kind = record
        owner = self.calls[uid]
        known = {**self.refs(owner), kind: f"{{{{vars.{variable(uid, kind)}}}}}"}
        options = [a for a in self.task.actions if a.method == "GET" and a.reads and a.needs and a.needs[-1] == kind and set(a.needs) <= set(known)]
        a = next((x for x in options if x.role == owner.action.role), options[0])
        self.steps.append(Step(title=title, do=self.request(a, known), assertions=list(checks), setup=setup))
        return f"{p}." if (p := parent_path(a.gives.get(kind, ""))) else ""

    def prefix(self, record: tuple[int, str]) -> str:
        """The same path without adding a step."""
        n = len(self.steps)
        found = self.read(record, "")
        del self.steps[n:]
        return found

    def build(self) -> ScenarioSpec:
        b, last = self.breach, self.calls[self.breach.uid]
        done: set[tuple] = set()
        for c in self.plan:
            if c.uid == last.uid:
                break
            fine = c.uid in self.trace.succeeded
            # A repaired application may refuse the same request on the same record a second time. That must not block.
            same = (c.action.method, c.action.path, *sorted(c.refs.items()))
            needed = fine and (not c.refs or c.action.gives or same not in done)
            done.add(same)
            works = self.check("count_success", "The step works", op="gte", number=1, oracle="heuristic") if c.twice == "together" else \
                self.check("http_status", "The step works", op="lt", number=400, oracle="heuristic")
            self.call(c, *([works] if needed else []), setup=bool(needed))
            if c.twice == "again":
                self.call(c)
            if fine:
                self.keep(c)
        getattr(self, f"_{b.kind}")(last)
        cleanup = [Step(title=f"Remove what “{c.action.name}” created", optional=True, do=self.request(a, {
            **self.refs(c), a.needs[-1]: f"{{{{vars.{variable(c.uid, a.needs[-1])}}}}}"}))
            for c in reversed(self.plan) if self._kept(c) and (a := self.remover(c))]
        a = last.action
        together = last.twice == "together"
        rule = b.rule_key or f"{a.method} {a.path} 5xx"
        return ScenarioSpec(
            key=f"stateful.{re.sub(r'[^a-zA-Z0-9]+', '-', rule).strip('-')}"[:250], title=b.message[:290], adapter="api",
            objective="The shortest sequence of requests that showed this.", feature_key=f"area.{resource(a.path)}" if resource(a.path) else None,
            category=TestCategory.CONCURRENCY if together else TestCategory.BUSINESS_LOGIC, risk=Severity.HIGH, priority=1,
            user_role=next((c.action.role for c in self.plan if c.action.role), None), mutates_state=True,
            destructive=any(isinstance(s.do, HttpRequest) and s.do.method == "DELETE" for s in self.steps), steps=self.steps, cleanup=cleanup,
            hypothesis=b.message[:500], technique="simultaneous_requests" if together else "stateful_sequence",
            rule_keys=[b.rule_key] if b.rule_key else [], evidence_requirements=[EvidenceType.API_EXCHANGE])

    def _kept(self, c: Call) -> bool:
        return any(isinstance(s.do, Extract) and s.do.var.endswith(f"_{c.uid}") for s in self.steps)

    # ---- the check at the end, by kind of violation
    def _after(self, c: Call) -> None:
        """The last call itself. What it created is kept when the check looks at it."""
        self.call(c)
        if c.twice == "again":
            self.call(c)
        self.keep(c)

    def _server_error(self, c: Call) -> None:
        check = self.check("no_server_error", "The server does not return a 5xx error", oracle="universal")
        self.call(c, check)
        if c.twice == "again":
            self.call(c, check)

    def _refused(self, c: Call) -> None:
        self.call(c, self.check("http_status", "The request is refused", op="gte", number=400))

    def _accepted(self, c: Call) -> None:
        if c.twice == "together":
            self.call(c, self.check("count_success", "No request with this value is accepted", op="eq", number=0))
        else:
            self._refused(c)

    def _unique(self, c: Call) -> None:
        if c.twice == "together":
            self.call(c, self.check("count_success", "At most one of the two is accepted", op="lte", number=1))
        else:
            self._refused(c)

    def _limit(self, c: Call) -> None:
        d, record = self.breach.data, self.breach.record
        self._after(c)
        op = ("gt" if d["exclusive"] else "gte") if d["low"] else ("lt" if d["exclusive"] else "lte")
        path = f"{self.prefix(record)}{d['field']}{'.length' if d['length'] else ''}"
        self.read(record, "Read the record", self.check(
            "json_path", f"{d['field']} stays inside its limit", expression=path, op=op, number=d["limit"]))

    def _transition(self, c: Call) -> None:
        d, record = self.breach.data, self.breach.record
        path = f"{self.prefix(record)}{d['field']}"
        self.read(record, "Read the state before", self.check(
            "json_path", f"{d['field']} is {d['old']}", expression=path, op="eq", value=d["old"], oracle="heuristic"), setup=True)
        self._after(c)
        self.read(record, "Read the state after", self.check(
            "json_path", f"{d['field']} does not become {d['new']}", expression=path, op="ne", value=d["new"]))

    def _formula(self, c: Call) -> None:
        self._after(c)
        d = self.breach.data
        self._capture({name: ((uid, kind), field) for name, (uid, kind, field) in d["sources"].items()})
        self.steps[-1].assertions.append(self.check("expression", self.breach.message[:300], expression=d["expression"]))

    def _capture(self, names: dict[str, tuple[tuple[int, str], str]]) -> None:
        for record in dict.fromkeys(r for r, _ in names.values()):
            prefix = self.read(record, "Read the record")
            for name, (_, field) in names.items():
                if names[name][0] == record:
                    self.steps.append(Step(title=f"Note {field}", do=Extract(var=name, source="json", expression=prefix + field)))

    def _changed_twice(self, c: Call) -> None:
        field, record = self.breach.data["field"], self.breach.record
        self.call(c)
        self.keep(c)
        self._capture({"first": (record, field)})
        self.call(c, title=f"{c.action.name}, a second time")
        self._capture({"second": (record, field)})
        self.steps[-1].assertions.append(self.check("expression", f"The second request does not change {field}", expression="second == first"))

    def _created_twice(self, c: Call) -> None:
        kind, path = next(iter(c.action.gives.items()))
        first = variable(c.uid, kind)
        self.call(c, self.check("http_status", "The first request works", op="lt", number=400, oracle="heuristic"), setup=True)
        self.keep(c)
        if not self._kept(c):
            self.steps.append(Step(title="Keep the first id", do=Extract(var=first, source="json", expression=path)))
        self.call(c, self.check("no_server_error", "The server does not return a 5xx error", oracle="universal"), title=f"{c.action.name}, a second time")
        # A refusal has no id. That is right as well, so this step may be skipped.
        self.steps.append(Step(title="Compare the ids", optional=True, do=Extract(var="again", source="json", expression=path), assertions=[
            self.check("json_path", "The second request returns the same record", expression=path, op="eq", value=f"{{{{vars.{first}}}}}")]))
