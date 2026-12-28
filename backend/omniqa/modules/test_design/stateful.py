"""The input of `logic.stateful`, from the API description and the rules. Pure."""

import re
from typing import Any

from omniqa_contracts.naming import entity_name, field_name
from omniqa_contracts.outside import moves_money, removes_data, sends_message
from omniqa_contracts.quality import (
    ApiAction,
    Invariant,
    OwnershipRule,
    PermissionRule,
    StatefulInput,
    StatementRule,
)

from ..scenarios.openapi import Op
from ..scenarios.violations import core
from .model import Api, Known, Resource

MOST_ACTIONS = 80


def build(api: Api, rules: list[Known], *, base_url: str, api_auth: Any, seed: int) -> tuple[StatefulInput | None, list[str]]:
    """(the input or None, what was left out and why)"""
    left_out: list[str] = []
    actions = [a for r in api.resources.values() for a in _of(api, r, left_out)]
    actions += _as_others(api, actions, rules)
    if not any(a.method != "GET" for a in actions):
        return None, left_out
    left_out += [f"{a.name}: more than {MOST_ACTIONS} actions" for a in actions[MOST_ACTIONS:]]
    invariants = [Invariant(rule_key=k.key, binding=k.binding, definition=k.definition) for k in rules if not isinstance(k.definition, StatementRule)]
    return StatefulInput(base_url=base_url, api_auth=api_auth, actions=actions[:MOST_ACTIONS], invariants=invariants[:200],
                         max_examples=min(80, 12 + 3 * len(actions)), seed=seed), left_out


def _kind(r: Resource) -> str:
    return f"{r.entity}_id"


def _of(api: Api, r: Resource, left_out: list[str]) -> list[ApiAction]:
    out = []
    outer = [p for p in re.findall(r"\{([^}]+)\}", r.path)]
    holder = next((x for x in api.resources.values() if outer and r.path.startswith(x.path + "/{") and x is not r), None)
    if len(outer) > 1 or (outer and holder is None):
        return []
    above = [_kind(holder)] if holder else []
    entity = r.entity
    options: list[tuple[str, Op | None, dict[str, Any]]] = [
        (f"create {entity}", r.create, {"gives": {_kind(r): r.id_path}, "changes": entity, "weight": 2}),
        (f"read {entity}", r.read, {"reads": entity, "gives": {_kind(r): f"{r.prefix}{r.id_path.rpartition('.')[2]}"}}),
        (f"change {entity}", r.change, {"changes": entity, "weight": 2}),
        *[(o.name, o, {"changes": entity, "weight": 3}) for o in r.actions],
        (f"delete {entity}", r.delete, {"changes": entity})]
    for name, op, more in options:
        if op is None:
            continue
        reason = "it may send a message to someone" if sends_message(op.method, op.path) else "it may move money" if moves_money(op.method, op.path) else ""
        role = api.role(op)
        if op.secured and role is None:
            reason = "no test account may use it"
        if removes_data(op.method, op.path) and not api.may_delete:
            reason = "this environment does not allow deleting"
        if reason:
            left_out.append(f"{op.name}: {reason}")
            continue
        own = [*above] if op is r.create else [*above, _kind(r)]
        fixed, refs = _references(api, op.doc.inline(op.body) if op.body else {})
        out.append(ApiAction(name=name, method=op.method, path=_path(op.url, own), json_schema=_with_examples(op) if op.body else None, fixed_body=fixed,
                             role=role, needs=[*dict.fromkeys(k for k in refs if k not in own), *own], expect=op.ok()[0], **more))
    return out


def _path(url: str, kinds: list[str]) -> str:
    params = re.findall(r"\{[^}]+\}", url)
    names = iter(kinds[-len(params):] if params else [])
    return re.sub(r"\{[^}]+\}", lambda m: f"{{{next(names, m.group(0)[1:-1])}}}", url)


def _references(api: Api, schema: Any) -> tuple[dict[str, Any], list[str]]:
    """The fields that hold ids, as `fixed_body`, also one level down in lists."""
    refs = api.references(schema)
    fixed: dict[str, Any] = {name: f"{{{_kind(r)}}}" for name, r in refs.items()}
    needs = [_kind(r) for r in refs.values()]
    for name, p in (core(schema)[0].get("properties") or {}).items():
        items = core(p)[0].get("items") if core(p)[0].get("type") == "array" else None
        if items and (inner := api.references(items)):
            fixed[name] = [{n: f"{{{_kind(r)}}}" for n, r in inner.items()}]
            needs += [_kind(r) for r in inner.values()]
    return fixed, needs


def _with_examples(op: Op) -> dict[str, Any]:
    """The inlined schema leaves examples out. They often are the only valid values, such as a real currency."""
    def add(raw: Any, plain: Any, depth: int = 0) -> Any:
        raw = op.doc.deref(raw)
        if not isinstance(raw, dict) or not isinstance(plain, dict) or depth > 5:
            return plain
        out = dict(plain)
        found = raw.get("example", raw.get("default"))
        if found is not None and not isinstance(found, dict | list):
            out["example"] = found
        if isinstance(plain.get("properties"), dict):
            out["properties"] = {n: add((raw.get("properties") or {}).get(n), p, depth + 1) for n, p in plain["properties"].items()}
        if isinstance(plain.get("items"), dict):
            out["items"] = add(raw.get("items"), plain["items"], depth + 1)
        return out

    return add(op.body, op.doc.inline(op.body))


def _as_others(api: Api, actions: list[ApiAction], rules: list[Known]) -> list[ApiAction]:
    """The same requests as someone who must be refused. Only where a rule says who may do it."""
    out: dict[str, ApiAction] = {}
    stated = {r.casefold() for k in rules if isinstance(k.definition, PermissionRule) for r in k.definition.roles}
    names_meet = any(r.casefold() in stated for r in api.facts.roles)

    def add(a: ApiAction, role: str | None) -> None:
        if role != a.role:
            name = f"{a.name} as {role or 'guest'}"
            out[name] = a.model_copy(update={"name": name, "role": role, "weight": 1})

    for k in rules:
        d = k.definition
        if isinstance(d, OwnershipRule) and len(api.ordinary) > 1:
            entity = entity_name(d.entity)
            for a in actions:
                if a.needs and entity_name(a.reads or a.changes or "") == entity and not (a.method == "POST" and a.gives):
                    add(a, api.ordinary[1])
        elif isinstance(d, PermissionRule) and names_meet and (op := api.operation(d.operation)):
            allowed = {r.casefold() for r in d.roles}
            for a in actions:
                if a.method == op.method and field_name(re.sub(r"\{[^}]+\}", "x", a.path)) == field_name(re.sub(r"\{[^}]+\}", "x", op.url)):
                    for role in [r for r in api.facts.roles if r.casefold() not in allowed][:2]:
                        add(a, role)
    return list(out.values())

