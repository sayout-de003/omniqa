"""What an experienced tester tries on any API without being told a rule: the same thing twice, two people at once, the last
item, something that is gone. These are conventions, so a failure is a possible defect and never a confirmed one."""

import re
from collections.abc import Iterator

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.naming import field_name
from omniqa_contracts.outside import moves_money, sends_message
from omniqa_contracts.scenario import ScenarioSpec

from ..scenarios.build import UNIQUE, check, no_5xx, request
from ..scenarios.openapi import Op
from ..scenarios.violations import core
from .model import QUANTITY, Api, Made, Maker, NotPossible, Resource, fields_of, last_word, stock_field
from .rules import attempt, refused, together

UNDO = re.compile(r"^(cancel|void|release|revert|withdraw|return)", re.I)
END = re.compile(r"^(cancel|void|close|archive|reject|expire|terminate|complete|finish)", re.I)
LIKELY_UNIQUE = re.compile(r"(^|_)(email|username|sku|slug)$")


def of_api(api: Api) -> Iterator[ScenarioSpec]:
    for r in api.resources.values():
        out: list[ScenarioSpec] = []
        for build in (_last_item, _too_many, _both_changes_kept, _old_version, _after_delete, _unique_at_once, _same_key):
            attempt(out, lambda build=build, r=r: build(api, r))
        for op in [o for o in r.actions if not sends_message(o.method, o.path)][:4]:
            for build in (_at_once, _undo, _after_end):
                attempt(out, lambda build=build, r=r, op=op: build(api, r, op))
        yield from out


def _consumer(api: Api, r: Resource) -> tuple[Resource, str]:
    """(the record that is used up when `r` is created, the field that says how many). An order and its product."""
    schemas = [r.body, *[core(p)[0].get("items") or {} for p in (r.body.get("properties") or {}).values() if core(p)[0].get("type") == "array"]]
    for schema in schemas:
        amount = next((n for n in core(schema)[0].get("properties") or {} if QUANTITY.search(field_name(n))), "")
        for used in api.references(schema).values():
            if stock_field(used) and used.read:
                return used, amount
    raise NotPossible("nothing is used up")


def _create_step(m: Maker, r: Resource, used: Made, values: dict, title: str = "", *checks):
    return request("POST", r.create.url, title, *checks, json_body=m.body(r.create, [used], values), auth_role=m.api.role(r.create))


def _flat(r: Resource) -> None:
    if "{" in r.create.path:
        raise NotPossible("it belongs to another record")


def _last_item(api: Api, r: Resource) -> ScenarioSpec:
    _flat(r)
    used, amount = _consumer(api, r)
    name, m = stock_field(used), Maker(api)
    item = m.create(used, {"*stock": 1})
    if item.body.get(name) != 1:
        raise NotPossible("the stock cannot be one")
    values = {amount: 1} if amount else {}
    m.role = api.role(r.create)
    m.add(together("Two visitors take the last one at the same moment", [_create_step(m, r, item, values) for _ in range(2)],
                   no_5xx(), check("count_success", "Only one of them gets it", severity=S.HIGH, op="lte", number=1)))
    shown = used.field_of(name)
    m.read(item, "Read what is left", check("json_path", f"{shown} is not negative", severity=S.HIGH, expression=used.prefix + shown, op="gte", number=0))
    return m.build(f"{r.entity}.last_{used.entity}", f"The last {_say(used)} cannot be taken twice", T.CONCURRENCY, r.create, "last_item",
                   "Both requests may read the stock before either of them has reduced it.", priority=1, risk=S.CRITICAL)


def _too_many(api: Api, r: Resource) -> ScenarioSpec:
    _flat(r)
    used, amount = _consumer(api, r)
    if not amount:
        raise NotPossible("no amount can be chosen")
    name, m = stock_field(used), Maker(api)
    item = m.create(used, {"*stock": 2})
    if item.body.get(name) != 2:
        raise NotPossible("the stock cannot be two")
    m.role = api.role(r.create)
    m.add(_create_step(m, r, item, {amount: 3}, "Ask for three", no_5xx(), refused("There are only two, so it is refused", "heuristic")))
    shown = used.field_of(name)
    m.read(item, "Read what is left", check("json_path", f"{shown} is not negative", severity=S.HIGH, expression=used.prefix + shown, op="gte", number=0))
    return m.build(f"{r.entity}.more_than_{used.entity}", f"No more can be taken than there is of a {_say(used)}", T.BUSINESS_LOGIC, r.create,
                   "limited_resource", "The amount may not be compared with the stock.", priority=1)


def _both_changes_kept(api: Api, r: Resource) -> ScenarioSpec:
    """Only for PATCH: a PUT replaces the record, so the last one wins by design."""
    if r.change is None or r.change.method != "PATCH" or r.read is None or r.shown is None:
        raise NotPossible("no partial change")
    options = []
    for n, p in fields_of(r.change).items():
        s = core(p)[0]
        if r.field_of(n) is None or s.get("enum") or s.get("format") or s.get("pattern") or n in api.references(r.change.doc.inline(r.change.body)):
            continue
        if s.get("type") == "string" and s.get("maxLength", 99) >= 12:
            options.append((n, f"{UNIQUE}{len(options)}"))
        elif s.get("type") in ("integer", "number") and s.get("minimum", 0) <= 4 <= s.get("maximum", 4):
            options.append((n, 4))
    if len(options) < 2:
        raise NotPossible("fewer than two free fields")
    m = Maker(api)
    made = m.create(r)
    pair = options[:2]
    m.add(together("Two people each change another field at the same moment", [m.action(made, r.change, "", values={n: v}) for n, v in pair],
                   no_5xx(), check("count_success", "Both changes are accepted", op="eq", number=2)))
    m.steps[-1].setup = True
    m.read(made, "Read it", *[check("json_path", f"{n} has the new value", severity=S.HIGH, expression=r.prefix + r.field_of(n), op="eq", value=v) for n, v in pair])
    return m.build(f"{r.entity}.both_changes", f"Two simultaneous changes of one {_say(r)} are both kept", T.CONCURRENCY, r.change, "lost_update",
                   "Each request may write back the whole record, with the old value of the other field.")


def _old_version(api: Api, r: Resource) -> ScenarioSpec:
    version = next((n for n in fields_of(r.change) if re.search(r"(^|_)(version|revision|etag)$", field_name(n))), None) if r.change else None
    shown = r.field_of(version) if version and r.shown else None
    if not version or not shown or not r.read:
        raise NotPossible("records have no version")
    m = Maker(api)
    made = m.create(r)
    m.read(made, "Read its version", setup=True)
    m.add(m.note("version", r.prefix + shown))
    values = {version: "{{vars.version}}"}
    m.act(made, r.change, "Change it", values=values, setup=True)
    m.act(made, r.change, "Change it again with the old version", no_5xx(), refused("A change based on an old version is refused", "heuristic"), values=values)
    return m.build(f"{r.entity}.old_version", f"A change of a {_say(r)} that is based on an old version is refused", T.DATA_INTEGRITY, r.change,
                   "stale_version", "The version may be stored but never compared.")


def _after_delete(api: Api, r: Resource) -> ScenarioSpec:
    op = r.change or next(iter(o for o in r.actions if not sends_message(o.method, o.path)), None)
    if r.delete is None or op is None:
        raise NotPossible("it cannot be deleted and changed")
    m = Maker(api)
    made = m.create(r)
    m.act(made, r.delete, "Delete it", setup=True)
    m.act(made, op, f"{op.name} on the deleted record", no_5xx(), refused("It is gone, so it cannot be changed", "heuristic", S.MEDIUM))
    m.cleanup = m.cleanup[1:] if api.may_delete else []
    return m.build(f"{r.entity}.after_delete", f"A deleted {_say(r)} cannot be changed", T.NEGATIVE, op, "after_delete",
                   "Only reading may know that it is gone.", risk=S.MEDIUM)


def _unique_at_once(api: Api, r: Resource) -> ScenarioSpec:
    _flat(r)
    name = next((n for n in r.body.get("properties") or {} if LIKELY_UNIQUE.search(field_name(n))), None)
    if name is None:
        raise NotPossible("nothing looks unique")
    m = Maker(api)
    proof = m.create(r)
    one = m.body(r.create, list(proof.parents))
    if name not in one:
        raise NotPossible("the example leaves it out")
    m.add(together(f"Create two with the same {name} at the same moment", [
        request("POST", r.create.url, "", json_body=one, auth_role=proof.role) for _ in range(2)],
        no_5xx(), check("count_success", "At most one of them is accepted", severity=S.HIGH, op="lte", number=1)))
    return m.build(f"{r.entity}.{field_name(name)}_at_once", f"Simultaneous requests cannot create two {_say(r)} records with one {name}", T.CONCURRENCY,
                   r.create, "simultaneous_requests", "The check for a duplicate may run before the other record is saved.")


def _same_key(api: Api, r: Resource) -> ScenarioSpec:
    header = next((p["name"] for p in r.create.params if p.get("in") == "header" and re.search(r"idempoten", p.get("name", ""), re.I)), None)
    if header is None:
        raise NotPossible("no idempotency key")
    _flat(r)
    m = Maker(api)
    proof = m.create(r)
    again = request("POST", r.create.url, "Send it with a key", json_body=m.body(r.create, list(proof.parents)), auth_role=proof.role,
                    headers={header: f"key-{UNIQUE}"})
    m.ready(again)
    m.add(m.note("first", r.id_path), again.model_copy(update={"title": "Send it again with the same key", "assertions": [no_5xx()]}))
    # A refusal is a correct answer as well. Then there is no id, and this step is skipped.
    compare = m.note("second", r.id_path, "Compare the ids")
    m.add(compare.model_copy(update={"optional": True, "assertions": [
        check("json_path", "It is the same record", severity=S.HIGH, expression=r.id_path, op="eq", value="{{vars.first}}")]}))
    return m.build(f"{r.entity}.same_key", f"The same idempotency key creates one {_say(r)}", T.RELIABILITY, r.create, "retry",
                   "The key may be accepted and ignored.", priority=1)


def _at_once(api: Api, r: Resource, op: Op) -> ScenarioSpec:
    """Compares two records that are treated the same way, once and twice at the same moment: the effect has to be equal.
    Whether the second request is refused or answered again does not matter."""
    m = Maker(api)
    changes = []
    for once in (True, False):
        made = m.create(r)
        watched = [made, *made.parents]
        side = "a" if once else "b"
        before = m.watch(watched, f"{side}_before")
        if not before:
            raise NotPossible("no effect can be observed")
        if once:
            m.act(made, op, f"{op.name} once", setup=True)
        else:
            step = m.action(made, op, "")
            m.add(together(f"{op.name} twice at the same moment", [step, step], no_5xx()))
        changes.append((before, m.watch(watched, f"{side}_after")))
    (a0, a1), (b0, b1) = changes
    m.steps[-1].assertions += [check("expression", f"{n} changes as much as for one request", severity=S.HIGH,
                                     expression=f"{b1[n]} - {b0[n]} == {a1[n]} - {a0[n]}") for n in a0 if n in b0]
    return m.build(f"{r.entity}.{last_word(op.path)}.at_once", f"{op.name} twice at the same moment has the effect of once", T.CONCURRENCY, op,
                   "simultaneous_requests", "Both requests may pass the check before either of them has saved its result.",
                   priority=1 if moves_money(op.method, op.path) else 2)


def _undo(api: Api, r: Resource, op: Op) -> ScenarioSpec:
    """Cancelling gives back what creating took. If creating took nothing, nothing is expected."""
    if not UNDO.match(last_word(op.path)):
        raise NotPossible("it undoes nothing")
    _flat(r)
    used, amount = _consumer(api, r)
    name = stock_field(used)
    m = Maker(api)
    item = m.create(used, {"*stock": 10})
    shown = used.prefix + used.field_of(name)
    for var, act in (("before", None), ("taken", "create"), ("after", "undo")):
        if act == "create":
            made = m.create(r, {amount: 2} if amount else {}, [item])
        elif act == "undo":
            m.act(made, op, "Undo it", setup=True)
        m.read(item, f"Read the {_say(used)}", setup=True)
        m.add(m.note(var, shown))
    m.steps[-1].assertions.append(check("expression", f"{name} is as before", severity=S.HIGH, expression="taken == before or after == before"))
    return m.build(f"{r.entity}.{last_word(op.path)}.gives_back", f"{op.name} gives back the {_say(used)}", T.BUSINESS_LOGIC, op, "inverse_operation",
                   "What was reserved may stay reserved.", priority=1)


def _after_end(api: Api, r: Resource, op: Op) -> ScenarioSpec:
    """The state after cancelling stays, whatever is tried next. The name of the state does not have to be known."""
    if not END.match(last_word(op.path)) or r.state is None or r.read is None:
        raise NotPossible("it ends nothing")
    others = [o for o in r.actions if o is not op and not END.match(last_word(o.path)) and not re.match(r"(re_?open|restore|undo|resume|re-?activate)", last_word(o.path), re.I)
              and not sends_message(o.method, o.path)][:3]
    if not others:
        raise NotPossible("nothing else can be done with it")
    m = Maker(api)
    made = m.create(r)
    m.act(made, op, op.name, setup=True)
    m.read(made, "Read the state", setup=True)
    m.add(m.note("ended", r.prefix + r.state))
    for o in others:
        m.act(made, o, f"Try {o.name}", no_5xx())
        m.read(made, "Read the state again", check("json_path", f"{r.state} has not changed", severity=S.HIGH, expression=r.prefix + r.state, op="eq",
                                                 value="{{vars.ended}}"))
    return m.build(f"{r.entity}.after_{last_word(op.path)}", f"Nothing more can be done with a {_say(r)} after {last_word(op.path)}", T.BUSINESS_LOGIC, op,
                   "forbidden_transition", "Other steps may not look at the state.", priority=1)


def _say(r: Resource) -> str:
    return r.entity.replace("_", " ")
