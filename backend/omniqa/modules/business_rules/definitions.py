"""Pure functions on rule definitions: comparing them, checking what a person typed, and saying them in one sentence."""

import hashlib
import json
import math
import re
from typing import Any

from omniqa_contracts.expressions import InvalidExpression, parse_expression, plain_names
from omniqa_contracts.naming import entity_name, field_name, resource, words
from omniqa_contracts.quality import (
    FormulaRule,
    IdempotencyRule,
    LimitRule,
    OwnershipRule,
    PermissionRule,
    RequiredRule,
    Rule,
    RuleDefinition,
    StatementRule,
    TransitionRule,
    UniqueRule,
)
from pydantic import TypeAdapter

from ...core.errors import Invalid
from ..knowledge_graph.paths import normalize

_ADAPTER: TypeAdapter[Any] = TypeAdapter(RuleDefinition)
_OPERATION = re.compile(r"(GET|POST|PUT|PATCH|DELETE) /\S*")


def parse(definition: dict[str, Any]) -> Any:
    return _ADAPTER.validate_python(definition)


def dump(d: Rule) -> dict[str, Any]:
    return d.model_dump(mode="json")


def operation(text: str) -> str:
    method, _, path = text.strip().partition(" ")
    return f"{method.upper()} {normalize(path.strip())}"


def canonical(d: Rule) -> str:
    """Two definitions that say the same give the same text, whoever wrote them."""
    data = dump(d)
    for key in ("entity",):
        if key in data:
            data[key] = entity_name(data[key])
    for key in ("field", "owner_field"):
        if key in data:
            data[key] = field_name(data[key])
    if isinstance(d, UniqueRule):
        data["fields"] = sorted(map(field_name, d.fields))
    elif isinstance(d, TransitionRule):
        data["states"], data["initial"] = sorted(d.states), sorted(d.initial)
        data["allowed"] = sorted({(c.source, c.to) for c in d.allowed})
    elif isinstance(d, OwnershipRule):
        data["routes"] = sorted(map(operation, d.routes))
    elif isinstance(d, PermissionRule):
        data["operation"], data["roles"] = operation(d.operation), sorted({r.lower() for r in d.roles})
    elif isinstance(d, IdempotencyRule):
        data["operation"] = operation(d.operation)
    elif isinstance(d, FormulaRule):
        data["expression"] = re.sub(r"\s+", "", d.expression)
    elif isinstance(d, LimitRule) and d.max_expression:
        data["max_expression"] = re.sub(r"\s+", "", d.max_expression)
    return json.dumps(data, sort_keys=True)


def digest(d: Rule) -> str:
    return hashlib.sha256(canonical(d).encode()).hexdigest()[:10]


def subject(d: Rule) -> str:
    """What the rule is about, for its key."""
    if isinstance(d, LimitRule | TransitionRule | RequiredRule):
        return f"{entity_name(d.entity)}.{field_name(d.field)}"
    if isinstance(d, UniqueRule):
        return f"{entity_name(d.entity)}.{'+'.join(sorted(map(field_name, d.fields)))}"
    if isinstance(d, FormulaRule | OwnershipRule):
        return entity_name(d.entity)
    return operation(d.operation) if isinstance(d, PermissionRule | IdempotencyRule) else ""


def entity_of(d: Rule) -> str:
    if isinstance(d, PermissionRule | IdempotencyRule):
        return resource(d.operation.partition(" ")[2])
    return entity_name(getattr(d, "entity", ""))


# ---------------------------------------------------------------- input of a person
def _name(value: str, what: str) -> None:
    if not value.strip() or len(value) > 120 or not words(value):
        raise Invalid(f"Give the {what} a name of at most 120 characters")


def _operation(value: str) -> None:
    if not _OPERATION.fullmatch(value.strip()) or len(value) > 300:
        raise Invalid("Write an operation as a method and a path, for example POST /orders/{id}/refund")


def _expression(text: str, whole: str) -> None:
    try:
        parse_expression(plain_names(whole))
    except InvalidExpression as e:
        raise Invalid(f"'{text[:80]}' cannot be used: {e}") from None


def validate(d: Rule, statement: str) -> None:
    """Raises Invalid with a sentence for people."""
    if hasattr(d, "entity"):
        _name(d.entity, "entity")
    if isinstance(d, LimitRule):
        _name(d.field, "field")
        if d.minimum is None and d.maximum is None and not d.max_expression:
            raise Invalid("A limit needs a minimum, a maximum or an expression")
        if any(v is not None and not math.isfinite(v) for v in (d.minimum, d.maximum)):
            raise Invalid("A limit must be a finite number")
        if d.minimum is not None and d.maximum is not None and (d.minimum > d.maximum or (d.exclusive and d.minimum == d.maximum)):
            raise Invalid("The minimum is larger than the maximum, so no value would be allowed")
        if d.of == "length" and any(v is not None and (v < 0 or v != int(v)) for v in (d.minimum, d.maximum)):
            raise Invalid("A length must be a whole number of 0 or more")
        if d.max_expression:
            _expression(d.max_expression, f"{d.max_expression} >= 0")  # alone, so that a bracket cannot close ours
            _expression(d.max_expression, f"value <= ({d.max_expression})")
    elif isinstance(d, RequiredRule):
        _name(d.field, "field")
    elif isinstance(d, UniqueRule):
        for f in d.fields:
            _name(f, "field")
    elif isinstance(d, FormulaRule):
        _expression(d.expression, d.expression)
    elif isinstance(d, TransitionRule):
        _name(d.field, "field")
        if len(set(d.states)) != len(d.states) or len(d.states) > 100 or any(not s.strip() or len(s) > 100 for s in d.states):
            raise Invalid("List between 2 and 100 different states")
        unknown = sorted({*d.initial, *(x for c in d.allowed for x in (c.source, c.to))} - set(d.states))
        if unknown:
            raise Invalid(f"These are not in the list of states: {', '.join(unknown)[:300]}")
        if d.complete and not d.allowed:
            raise Invalid("A complete list of changes cannot be empty")
    elif isinstance(d, OwnershipRule):
        for r in d.routes:
            _operation(r)
    elif isinstance(d, PermissionRule | IdempotencyRule):
        _operation(d.operation)
        if isinstance(d, PermissionRule) and (not d.roles or any(not r.strip() or len(r) > 80 for r in d.roles)):
            raise Invalid("Name at least one role")
    elif isinstance(d, StatementRule) and not statement.strip():
        raise Invalid("Write the rule as a sentence")
    if len(json.dumps(dump(d))) > 20_000:
        raise Invalid("The rule is too large")


def _number(v: float) -> str:
    return str(int(v)) if v == int(v) else str(v)


def describe(d: Rule) -> str:
    def say(name: str) -> str:
        return " ".join(words(name))

    if isinstance(d, LimitRule):
        parts = [f"{'more than' if d.exclusive else 'at least'} {_number(d.minimum)}"] if d.minimum is not None else []
        parts += [f"{'less than' if d.exclusive else 'at most'} {_number(d.maximum)}"] if d.maximum is not None else []
        parts += [f"{'less than' if d.exclusive else 'at most'} {d.max_expression}"] if d.max_expression else []
        verb = "must have a length of" if d.of == "length" else "must be"
        text = f"{say(d.entity)} {say(d.field)} {verb} {' and '.join(parts)}."
    elif isinstance(d, RequiredRule):
        text = f"{say(d.entity)} {say(d.field)} is required."
    elif isinstance(d, UniqueRule):
        text = f"two {say(d.entity)} records cannot have the same {' and '.join(map(say, d.fields))}."
    elif isinstance(d, TransitionRule):
        moves = ", ".join(f"{c.source} to {c.to}" for c in d.allowed)
        text = (f"{say(d.entity)} {say(d.field)} {'changes only' if d.complete else 'can change'} from {moves}." if moves else
                f"{say(d.entity)} {say(d.field)} is one of {', '.join(d.states)}.")
    elif isinstance(d, FormulaRule):
        text = f"for each {say(d.entity)}: {d.expression}."
    elif isinstance(d, OwnershipRule):
        text = f"only its owner may use a record of type {say(d.entity)}."
    elif isinstance(d, PermissionRule):
        text = f"only {' or '.join(d.roles)} may call {d.operation}."
    elif isinstance(d, IdempotencyRule):
        text = f"calling {d.operation} twice has the effect of calling it once."
    else:
        text = ""
    return (text[:1].upper() + text[1:])[:2000]


# ---------------------------------------------------------------- contradictions
def _edge(value: float, exclusive: bool, lower: bool) -> float:
    """More than 0 and at least 1 are the same limit for whole numbers, and most limits are about whole numbers."""
    return value + (1 if lower else -1) if exclusive and value == int(value) else value


def contradict(a: Rule, b: Rule) -> str | None:
    """Why two rules cannot both be right, or None. Only what is certain from the definitions."""
    if isinstance(a, LimitRule) and isinstance(b, LimitRule):
        if (entity_name(a.entity), field_name(a.field), a.of) != (entity_name(b.entity), field_name(b.field), b.of):
            return None
        for low, high in ((a, b), (b, a)):
            if low.minimum is not None and high.maximum is not None and (
                    low.minimum > high.maximum or (low.minimum == high.maximum and (low.exclusive or high.exclusive))):
                return "No value fits both limits"
        if a.of == "length":
            return None  # a column of 255 characters behind a form that takes 80 is ordinary
        for lower, x, y in ((True, a.minimum, b.minimum), (False, a.maximum, b.maximum)):
            if x is not None and y is not None and _edge(x, a.exclusive, lower) != _edge(y, b.exclusive, lower):
                return f"Two different {'minimums' if lower else 'maximums'} for one field"
    elif isinstance(a, TransitionRule) and isinstance(b, TransitionRule):
        if (entity_name(a.entity), field_name(a.field)) != (entity_name(b.entity), field_name(b.field)):
            return None
        for one, table in ((a, b), (b, a)):
            allowed = {(c.source, c.to) for c in table.allowed}
            for c in one.allowed if table.complete else ():
                if {c.source, c.to} <= set(table.states) and (c.source, c.to) not in allowed:
                    return f"The change from {c.source} to {c.to} is both allowed and forbidden"
    elif isinstance(a, PermissionRule) and isinstance(b, PermissionRule):
        if operation(a.operation) == operation(b.operation) and {r.lower() for r in a.roles} != {r.lower() for r in b.roles}:
            return "Two different lists of roles for one operation"
    elif isinstance(a, FormulaRule) and isinstance(b, FormulaRule) and entity_name(a.entity) == entity_name(b.entity):
        left, right = (re.fullmatch(r"\s*([\w.]+)\s*==(?!=)\s*(.+)", x.expression, re.S) for x in (a, b))
        if left and right and field_name(left[1].split(".")[-1]) == field_name(right[1].split(".")[-1]) and _plain(left[2]) != _plain(right[2]):
            return "Two different calculations of one value"
    return None


def impossible(d: Rule) -> bool:
    return isinstance(d, LimitRule) and d.minimum is not None and d.maximum is not None and (
        d.minimum > d.maximum or (d.exclusive and d.minimum == d.maximum))


def _plain(text: str) -> str:
    text = re.sub(r"\s+", "", text)
    m = re.fullmatch(r"round\((.+?)(,\d+)?\)", text)
    return m[1] if m else text
