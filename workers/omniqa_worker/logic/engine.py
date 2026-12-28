"""Plays a sequence against the live application, keeps the state of every record it created, and compares each change
with the rules. The application is never reset: a sequence only looks at records of its own."""

import itertools
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from omniqa_contracts.expressions import (
    InvalidExpression,
    NotEvaluable,
    parse_expression,
    plain_names,
    to_number,
    tolerant,
)
from omniqa_contracts.naming import entity_name, field_name
from omniqa_contracts.quality import (
    ApiAction,
    FormulaRule,
    IdempotencyRule,
    Invariant,
    LimitRule,
    OwnershipRule,
    PermissionRule,
    RequiredRule,
    StatefulInput,
    StatefulResult,
    TransitionRule,
    UniqueRule,
)
from omniqa_contracts.scenario import HttpRequest

from ..common import MISSING, Placeholders, json_path
from ..errors import EnvironmentFailure
from ..http_client import HttpClient, HttpLogin, HttpResult, signed_out
from .plan import Call, Plan, same_operation
from .values import fill

SIGN_IN_TRIES = 5
GATEWAY = {502, 503, 504}  # an overloaded or restarting environment, not the logic of the application
VOLATILE = re.compile(r"(^|_)(at|time|date|timestamp|version|revision|updated|modified|etag)$")


@dataclass
class Record:
    """One record that a sequence created."""

    entity: str
    kind: str
    uid: int
    number: int  # which of the answers of the call gave it
    known: dict[str, Any]  # its own id and those of its parents
    role: str | None
    state: Any = None  # None = not read, or gone


@dataclass
class Breach:
    kind: str
    rule_key: str | None
    message: str
    uid: int
    binding: bool = False
    record: tuple[int, str] | None = None  # call and kind of value of the record that shows it
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def identity(self) -> str:
        return self.rule_key or f"5xx {self.data['operation']}"


@dataclass
class Trace:
    breaches: list[Breach] = field(default_factory=list)
    succeeded: set[int] = field(default_factory=set)
    exchanges: list[dict[str, Any]] = field(default_factory=list)


class QuietClient(HttpClient):
    """Thousands of generated requests are not evidence. The handler keeps those of a violation."""

    def record(self, step: HttpRequest, results: list[HttpResult]) -> None:
        del self.log[:-50]


def lookup(state: Any, name: str) -> tuple[str, Any]:
    """(key, value) of a field, however the answer writes its name."""
    if isinstance(state, dict):
        for k, v in state.items():
            if field_name(k) == field_name(name):
                return k, v
    return "", MISSING


def numbers(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict):
        return {}
    return {k: v for k, v in state.items() if to_number(v) is not None and not VOLATILE.search(field_name(k))}


def parent_path(path: str) -> str:
    return path.rpartition(".")[0]


class Engine:
    def __init__(self, ctx: Any, task: StatefulInput, result: StatefulResult):
        self.ctx, self.task, self.result = ctx, task, result
        self.http = QuietClient(ctx, task.base_url)
        self.login = HttpLogin(self.http)
        self.readers: dict[str, list[ApiAction]] = {}
        for a in task.actions:
            if a.method == "GET" and a.reads and a.needs:
                self.readers.setdefault(entity_name(a.reads), []).append(a)
        self.watch = any(not isinstance(i.definition, OwnershipRule | PermissionRule) for i in task.invariants)
        self.accepted: set[str] = set()
        self.refused: dict[str, int] = {}
        self.records: list[Record] = []
        self.parents: dict[int, set[int]] = {}  # call -> the calls whose records it refers to
        self.counting = True

    # ---- requests
    def _send(self, a: ApiAction, known: dict[str, Any], body: Any = None, at_once: int = 1) -> list[HttpResult]:
        self.ctx.check_cancelled()
        path = re.sub(r"\{(\w+)\}", lambda m: quote(str(known.get(m.group(1), m.group(0))), safe=""), a.path)
        step = HttpRequest(method=a.method, url=path, json_body=self.values.resolve(fill(body, known)), auth_role=a.role,
                           repeat=at_once, concurrent=at_once > 1)
        results = self.login.send(step, a.role)
        self.result.requests += len(results)
        self._check_sign_in(a.role, results)
        self.trace.exchanges.append({"action": a.name, "method": a.method, "path": path, "body": step.json_body, "role": a.role,
                                     "answers": [{"status": r.status, "body": r.body[:2000]} for r in results]})
        return results

    def _check_sign_in(self, role: str | None, results: list[HttpResult]) -> None:
        if role is None or role in self.accepted:
            return
        if any(200 <= r.status < 300 for r in results):
            self.accepted.add(role)
        elif all(map(signed_out, results)):
            self.refused[role] = self.refused.get(role, 0) + 1
            if self.refused[role] >= SIGN_IN_TRIES:
                raise EnvironmentFailure(f"The API did not accept the sign-in as {role}")

    def _read(self, r: Record) -> Any:
        """The state of a record, None when it is gone or nothing can show it."""
        options = [a for a in self.readers.get(r.entity, []) if set(a.needs) <= set(r.known)]
        if not options:
            return None
        a = next((x for x in options if x.role == r.role), options[0])
        answer = self._send(a, r.known)[0]
        if answer.status != 200:
            return None
        found = json_path(answer.json, parent_path(a.gives.get(r.kind, ""))) if answer.json is not MISSING else None
        return found if isinstance(found, dict) else None

    # ---- a sequence
    def play(self, plan: Plan, ignore: set[str] = frozenset(), only: str | None = None) -> Trace:
        """Stops at the first new breach. `only` looks for one breach and counts nothing, for shortening a plan."""
        self.counting = only is None
        self.trace, self.values, self.records = Trace(), Placeholders(), []
        self.parents = {}
        try:
            for call in plan:
                found = [b for b in self._perform(call) if b.identity not in ignore and only in (None, b.identity)]
                if found:
                    self.trace.breaches = list({b.identity: b for b in found}.values())
                    break
        finally:
            if self.counting:
                self.result.sequences += 1
        self._tidy()
        return self.trace

    def _known(self, call: Call) -> dict[str, Any] | None:
        """The ids the call needs, or None when an earlier call did not give them."""
        known: dict[str, Any] = {}
        for kind, uid in call.refs.items():
            r = next((r for r in self.records if r.uid == uid and r.kind == kind), None)
            if r is None:
                return None
            known = {**r.known, **known, kind: r.known[kind]}
        return known

    def _touched(self, call: Call) -> list[Record]:
        """The records a call refers to, and those they refer to in turn."""
        uids, found = set(call.refs.values()), []
        for r in reversed(self.records):
            if r.uid in uids or r.uid == call.uid:
                found.append(r)
                uids |= self.parents.get(r.uid, set())
        return found[::-1]

    def _perform(self, call: Call) -> Iterator[Breach]:
        self.parents[call.uid] = set(call.refs.values())
        known = self._known(call)
        if known is None:
            return
        a = call.action
        owners = {r.role for r in self._touched(call) if (r.uid, r.kind) in {(u, k) for k, u in call.refs.items()}}
        before = self._states(call)
        results = self._send(a, known, call.body, 2 if call.twice == "together" else 1)
        self._remember(call, known, results)
        between = None
        if call.twice == "again" and 200 <= results[0].status < 300:
            between = self._refresh(call)
            results += self._send(a, known, call.body)
            self._remember(call, known, results[1:], start=1)
        good = [r for r in results if 200 <= r.status < 300]
        if good:
            self.trace.succeeded.add(call.uid)
            if self.counting:
                self.result.actions_succeeded[a.name] = self.result.actions_succeeded.get(a.name, 0) + 1
        for r in results:
            if r.status >= 500 and r.status not in GATEWAY:
                yield Breach("server_error", None, f"{a.method} {a.path} answers with status {r.status}", call.uid,
                             data={"operation": f"{a.method} {a.path}"})
        after = self._refresh(call) if a.method != "GET" and (good or before) else {}
        self._note_transitions(before, after)
        for i in self.task.invariants:
            for held, breach in self._judge(i, call, good, owners, before, between, after):
                if self.counting:
                    self.result.invariants_checked[i.rule_key] = self.result.invariants_checked.get(i.rule_key, 0) + 1
                if not held and breach:
                    yield breach

    def _states(self, call: Call) -> dict[tuple[int, str, int], Any]:
        return {(r.uid, r.kind, r.number): r.state for r in self._touched(call) if r.state is not None}

    def _refresh(self, call: Call) -> dict[tuple[int, str, int], Any]:
        if self.watch:
            for r in self._touched(call):
                r.state = self._read(r)
        return self._states(call)

    def _remember(self, call: Call, known: dict[str, Any], results: list[HttpResult], start: int = 0) -> None:
        a = call.action
        if a.method != "POST":
            return
        for n, answer in enumerate(results, start):
            if not 200 <= answer.status < 300 or answer.json is MISSING:
                continue
            for kind, path in a.gives.items():
                value = json_path(answer.json, path)
                if value is not MISSING and not isinstance(value, dict | list | bool | type(None)):
                    entity = entity_name(a.changes or kind.removesuffix("_id"))
                    self.records.append(Record(entity, kind, call.uid, n, {**known, kind: value}, a.role))

    def _tidy(self) -> None:
        if not self.ctx.policy.allow_destructive:
            return
        for r in reversed(self.records):
            remove = next((a for a in self.task.actions if a.method == "DELETE" and a.needs and a.needs[-1] == r.kind
                           and a.role == r.role and set(a.needs) <= set(r.known)), None)
            if remove:
                self._send(remove, r.known)

    def _note_transitions(self, before: dict, after: dict) -> None:
        for i in self.task.invariants:
            d = i.definition
            if not isinstance(d, TransitionRule) or not self.counting:
                continue
            for r in self.records:
                key = (r.uid, r.kind, r.number)
                old, new = lookup(before.get(key), d.field)[1], lookup(after.get(key), d.field)[1]
                seen = (d.entity, str(old), str(new))
                if r.entity == entity_name(d.entity) and MISSING not in (old, new) and old != new and seen not in self.result.transitions_seen:
                    self.result.transitions_seen.append(seen)

    # ---- rules. Each yields (held, breach); nothing at all when it could not be evaluated.
    def _judge(self, i: Invariant, call: Call, good: list[HttpResult], owners: set, before: dict, between: dict | None,
               after: dict) -> Iterator[tuple[bool, Breach | None]]:
        d, a = i.definition, call.action
        records = [r for r in self._touched(call) if (r.uid, r.kind, r.number) in after]

        def breach(kind: str, message: str, record: Record | None = None, **data: Any) -> Breach:
            return Breach(kind, i.rule_key, message, call.uid, i.binding, (record.uid, record.kind) if record else None, data)

        if isinstance(d, PermissionRule):
            if same_operation(d.operation, a) and good:
                who = a.role or "guest"
                allowed = who.casefold() in {r.casefold() for r in d.roles}
                yield allowed, breach("refused", f"{who} may use {a.method} {a.path}")
            elif same_operation(d.operation, a):
                yield True, None
            return
        if isinstance(d, OwnershipRule):
            about = entity_name(a.reads or a.changes or "") == entity_name(d.entity)
            if (any(same_operation(x, a) for x in d.routes) if d.routes else about) and a.role and owners - {a.role, None}:
                yield not good, breach("refused", f"{a.role} may use {a.method} {a.path} on a record of another user")
            return
        if isinstance(d, IdempotencyRule):
            if same_operation(d.operation, a) and between is not None:
                yield from self._once(call, good, between, after, breach)
            return
        if isinstance(d, UniqueRule):
            yield from self._unique(d, call, records, breach)
            return
        if isinstance(d, RequiredRule | LimitRule):
            yield from self._accepted(d, call, good, records, breach)
        for r in records:
            if r.entity != entity_name(getattr(d, "entity", "")):
                continue
            state = after[r.uid, r.kind, r.number]
            if isinstance(d, LimitRule):
                yield from self._limit(d, r, state, records, breach)
            elif isinstance(d, TransitionRule) and d.complete:
                yield from self._transition(d, r, before.get((r.uid, r.kind, r.number)), state, 2 if call.twice else 1, breach)
            elif isinstance(d, FormulaRule):
                yield from self._formula(d.expression, r, records, breach)

    def _once(self, call: Call, good: list[HttpResult], between: dict, after: dict, breach) -> Iterator[tuple[bool, Breach | None]]:
        kind = next(iter(call.action.gives), None)
        ids = [r.known[r.kind] for r in self.records if r.uid == call.uid and r.kind == kind]
        if kind and len(ids) > 1:
            yield ids[0] == ids[1], breach("created_twice", f"{call.action.method} {call.action.path} sent twice creates two records")
            if ids[0] != ids[1]:
                return
        for r in self._touched(call):
            key = (r.uid, r.kind, r.number)
            old, new = numbers(between.get(key)), numbers(after.get(key))
            for name in old.keys() & new.keys():
                yield old[name] == new[name], breach("changed_twice", f"{call.action.method} {call.action.path} sent twice changes "
                                                     f"{r.entity} {name} from {old[name]} to {new[name]} the second time", r, field=name)

    def _unique(self, d: UniqueRule, call: Call, touched: list[Record], breach) -> Iterator[tuple[bool, Breach | None]]:
        # Only a call that changed such a record can have broken the rule now.
        mine = [r for r in touched if r.entity == entity_name(d.entity) and r.uid in {call.uid, *call.refs.values()}]
        if call.action.method == "DELETE" or not mine:
            return
        rows = {id(r): tuple(lookup(r.state, f)[1] for f in d.fields) for r in self.records
                if r.entity == entity_name(d.entity) and r.state is not None}
        for a, b in itertools.combinations([r for r in self.records if id(r) in rows], 2):
            if (a not in mine and b not in mine) or a.known[a.kind] == b.known[b.kind] or any(v in (MISSING, None, "") for v in rows[id(a)]):
                continue
            yield rows[id(a)] != rows[id(b)], breach("unique", f"Two {d.entity} records have the same {', '.join(d.fields)}")

    def _accepted(self, d: RequiredRule | LimitRule, call: Call, good: list[HttpResult], records: list[Record],
                  breach) -> Iterator[tuple[bool, Breach | None]]:
        """An invalid value that was sent and accepted."""
        a, body = call.action, call.body
        if entity_name(a.changes or "") != entity_name(d.entity) or not isinstance(body, dict):
            return
        name, sent = lookup(body, d.field)
        own = next((r for r in reversed(records) if r.entity == entity_name(d.entity)), None)
        saved = lookup(own.state, d.field)[1] if own else MISSING
        if isinstance(d, RequiredRule):
            properties = {field_name(p) for p in (a.json_schema or {}).get("properties") or {}}
            if a.gives and a.method == "POST" and field_name(d.field) in properties and sent in (MISSING, None):
                if good and saved is MISSING:
                    return  # accepted, and nothing shows whether a default was used
                yield not (good and saved in (None, "")), breach("accepted", f"{a.method} {a.path} accepts a {d.entity} without {d.field}")
            return
        if name and (size := measure(d, sent)) is not None and d.max_expression is None and not inside(d, size):
            stored = measure(d, saved)
            corrected = stored is not None and inside(d, stored)
            yield not good or corrected, breach("accepted", f"{a.method} {a.path} accepts {d.field} = {str(sent)[:60]}")

    def _limit(self, d: LimitRule, r: Record, state: Any, records: list[Record], breach) -> Iterator[tuple[bool, Breach | None]]:
        name, value = lookup(state, d.field)
        size = measure(d, value)
        if size is None:
            return
        if d.minimum is not None or d.maximum is not None:
            low = d.minimum is not None and (size <= d.minimum if d.exclusive else size < d.minimum)
            yield inside(d, size), breach("limit", f"{d.entity} {d.field} becomes {size}", r, field=name, low=low,
                                          limit=d.minimum if low else d.maximum, exclusive=d.exclusive, length=d.of == "length")
        if d.max_expression and d.of == "value":
            text = f"{field_name(d.field)} {'<' if d.exclusive else '<='} ({plain_names(d.max_expression)})"
            yield from self._formula(text, r, records, breach)

    def _transition(self, d: TransitionRule, r: Record, before: Any, state: Any, steps: int, breach) -> Iterator[tuple[bool, Breach | None]]:
        old, (name, new) = lookup(before, d.field)[1], lookup(state, d.field)
        if MISSING in (old, new) or old == new or not {old, new} <= set(d.states):
            return
        reach = {old}
        for _ in range(steps):
            reach |= {c.to for c in d.allowed if c.source in reach}
        yield new in reach, breach("transition", f"{d.entity} goes from {old} to {new}", r, field=name, old=old, new=new)

    def _formula(self, text: str, r: Record, records: list[Record], breach) -> Iterator[tuple[bool, Breach | None]]:
        try:
            expression = parse_expression(tolerant(plain_names(text)))
        except InvalidExpression:
            return
        values, sources = {}, {}
        for name in expression.names:
            found = self.resolve_name(name, r, records)
            if found is None:
                return
            values[name], sources[name] = found[0], (found[1].uid, found[1].kind, found[2])
        try:
            held = expression.evaluate(values)
        except NotEvaluable:
            return
        shown = ", ".join(f"{k.replace('__', '.')} = {v}" for k, v in sorted(values.items()))
        yield held, breach("formula", f"{text} does not hold: {shown}", r, expression=expression.text, sources=sources)

    @staticmethod
    def resolve_name(name: str, r: Record, records: list[Record]) -> tuple[Any, Record, str] | None:
        """A field of the record itself, or `entity__field` of the one related record of that type."""
        key, value = lookup(r.state, name)
        if key:
            return value, r, key
        entity, _, rest = name.partition("__")
        related = [x for x in records if x.entity == entity_name(entity) and x.state is not None and (x is r or x.entity != r.entity)]
        if rest and len(related) == 1:
            key, value = lookup(related[0].state, rest)
            if key:
                return value, related[0], key
        return None


def measure(d: LimitRule, value: Any) -> float | None:
    if d.of == "length":
        return len(value) if isinstance(value, str | list) else None
    found = to_number(value)
    return None if found is None else float(found)


def inside(d: LimitRule, size: float) -> bool:
    if d.minimum is not None and (size < d.minimum or (d.exclusive and size == d.minimum)):
        return False
    return d.maximum is None or size < d.maximum or (size == d.maximum and not d.exclusive)
