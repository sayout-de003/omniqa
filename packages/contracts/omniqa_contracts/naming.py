"""One name for one thing. `OrderCreate`, `orders`, `CreateOrderDto` and `order` are all the entity `order`, so that a rule
read in the code can be compared with one seen in the running application."""

import re

_AROUND = {"create", "update", "new", "edit", "patch", "in", "input", "out", "output", "request", "response", "schema", "dto",
           "payload", "form", "params", "body", "model", "base", "data", "read", "write", "serializer", "validator", "validation",
           "command", "args", "entity", "add", "record"}


def words(name: str) -> list[str]:
    """orderItems, OrderItems, order-items and order_items -> ["order", "items"]"""
    return [w.lower() for w in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", name)]


def singular(word: str) -> str:
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith(("sses", "xes", "ches", "shes")):
        return word[:-2]
    return word[:-1] if word.endswith("s") and not word.endswith(("ss", "us", "is")) and len(word) > 3 else word


def entity_name(name: str) -> str:
    """snake_case and singular, without the words that only say what a class is for."""
    parts = words(name)
    while len(parts) > 1 and parts[-1] in _AROUND:
        parts.pop()
    while len(parts) > 1 and parts[0] in _AROUND:
        parts.pop(0)
    return "_".join([*parts[:-1], singular(parts[-1])]) if parts else ""


def field_name(name: str) -> str:
    return "_".join(words(name))


def resource(path: str) -> str:
    """The entity that a path is about: /api/orders/{id}/refund -> order, /carts/{id}/items -> item."""
    parts = [p for p in path.split("?")[0].split("/") if p]
    best = ""
    for i, p in enumerate(parts):
        if p[0] in "{:<[" or p.lower() == "api" or re.fullmatch(r"v\d+", p, re.I):
            continue
        following = parts[i + 1] if i + 1 < len(parts) else ""
        last = (words(p) or [""])[-1]
        if singular(last) != last or following[:1] in ("{", ":", "<", "["):
            best = p
        elif not best and p.lower() not in ("admin", "auth", "account", "internal", "public"):
            best = p
    return entity_name(best)
