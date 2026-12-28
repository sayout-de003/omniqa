"""The language of the `expression` check: "after == before - 1".

Workers evaluate it and the control plane validates it with the same parser. Nothing is ever executed: the text becomes a
Python syntax tree, every node must be on a short list, and this module does the arithmetic itself, with decimals.

A missing or non-numeric value raises NotEvaluable. It never makes a check false.
"""

import ast
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Context, Decimal, DecimalException, localcontext
from typing import Any

MAX_TEXT = 500
MAX_NODES = 120
MAX_DEPTH = 25
MAX_DIGITS = 40
MAX_PLACES = 10  # second argument of round

_NUMBER = re.compile(r"[0-9]+(\.[0-9]*)?|\.[0-9]+")
_VALUE = re.compile(r"[+-]?([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]{1,4})?")
_BINARY: dict[type, Callable[[Decimal, Decimal], Decimal]] = {
    ast.Add: lambda a, b: a + b, ast.Sub: lambda a, b: a - b, ast.Mult: lambda a, b: a * b, ast.Div: lambda a, b: a / b}
_COMPARE = (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE)
_ARGUMENTS = {"abs": (1, 1), "min": (2, 20), "max": (2, 20), "round": (1, 2)}


class InvalidExpression(ValueError):
    """The text is not in the language, whatever the values are."""


class NotEvaluable(ValueError):
    """The text is fine, but a value is missing, is not a number, or leads to a division by zero."""


def to_number(value: Any) -> Decimal | None:
    """A number, or text that is nothing but one in the usual notation. "12,50 EUR" and true are not numbers."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal | str):
        return None
    text = str(value).strip()
    if len(text) > MAX_DIGITS + 10 or not _VALUE.fullmatch(text):
        return None
    number = Decimal(text)
    return number if abs(number.adjusted()) <= MAX_DIGITS and len(number.as_tuple().digits) <= MAX_DIGITS else None


def _same(a: Decimal, b: Decimal) -> bool:
    """Whole numbers are compared exactly. Otherwise the last digits, which come from binary floating point in the
    application's own answer (59.970000000000006) or from a division here, do not count."""
    if a == b:
        return True
    if a == a.to_integral_value() and b == b.to_integral_value():
        return False
    return abs(a - b) <= max(Decimal("1e-12"), Decimal("1e-15") * max(abs(a), abs(b)))


def _compare(op: ast.cmpop, a: Decimal, b: Decimal) -> bool:
    same = _same(a, b)
    if isinstance(op, ast.Eq):
        return same
    if isinstance(op, ast.NotEq):
        return not same
    if isinstance(op, ast.Lt):
        return a < b and not same
    if isinstance(op, ast.LtE):
        return a < b or same
    if isinstance(op, ast.Gt):
        return a > b and not same
    return a > b or same


@dataclass(frozen=True)
class Expression:
    text: str
    names: frozenset[str]
    _tree: ast.expr

    def evaluate(self, values: Mapping[str, Any]) -> bool:
        """Raises NotEvaluable, also when only a part that `and` or `or` would skip has no value."""
        known: dict[str, Decimal] = {}
        for name in sorted(self.names):
            if name not in values:
                raise NotEvaluable(f"{name} has no value")
            number = to_number(values[name])
            if number is None:
                raise NotEvaluable(f"{name} is not a number: {str(values[name])[:60]!r}")
            known[name] = number
        try:
            with localcontext(Context(prec=60, Emin=-999, Emax=999)):
                return bool(_value(self._tree, known))
        except DecimalException:  # division by zero, or a result beyond every limit
            raise NotEvaluable("the calculation has no result, for example because of a division by zero") from None


def _value(node: ast.expr, known: dict[str, Decimal]) -> Any:
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return known[node.id]
    if isinstance(node, ast.BinOp):
        return _BINARY[type(node.op)](_value(node.left, known), _value(node.right, known))
    if isinstance(node, ast.UnaryOp):
        v = _value(node.operand, known)
        return not v if isinstance(node.op, ast.Not) else -v if isinstance(node.op, ast.USub) else v
    if isinstance(node, ast.BoolOp):
        found = [_value(x, known) for x in node.values]
        return all(found) if isinstance(node.op, ast.And) else any(found)
    if isinstance(node, ast.Compare):
        chain = [_value(x, known) for x in (node.left, *node.comparators)]
        return all(_compare(op, a, b) for op, a, b in zip(node.ops, chain, chain[1:], strict=False))
    args = [_value(x, known) for x in node.args]  # type: ignore[attr-defined]
    name = node.func.id  # type: ignore[attr-defined]
    if name == "abs":
        return abs(args[0])
    if name in ("min", "max"):
        return min(args) if name == "min" else max(args)
    # Half up, as people round amounts. Python's own round() takes 2.5 to 2.
    return args[0].quantize(Decimal(1).scaleb(-int(args[1]) if len(args) == 2 else 0), rounding=ROUND_HALF_UP)


class _Checker:
    def __init__(self, text: str):
        self.text = text
        self.nodes = 0
        self.names: set[str] = set()

    def check(self, node: ast.expr, wants: str, depth: int = 0) -> None:
        """`wants` is "number" or "truth": a comparison is no number, and a number is not true or false."""
        self.nodes += 1
        if self.nodes > MAX_NODES or depth > MAX_DEPTH:
            raise InvalidExpression("The expression is too complex")
        gives = "number"
        parts: list[tuple[ast.expr, str]] = []
        if isinstance(node, ast.Constant):
            self._constant(node)
        elif isinstance(node, ast.Name):
            if node.id in _ARGUMENTS:
                raise InvalidExpression(f"{node.id} is a function and needs parentheses")
            self.names.add(node.id)
        elif isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            parts = [(node.left, "number"), (node.right, "number")]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            gives, parts = "truth", [(node.operand, "truth")]
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
            parts = [(node.operand, "number")]
        elif isinstance(node, ast.BoolOp):
            gives, parts = "truth", [(x, "truth") for x in node.values]
        elif isinstance(node, ast.Compare) and all(isinstance(op, _COMPARE) for op in node.ops):
            gives, parts = "truth", [(x, "number") for x in (node.left, *node.comparators)]
        elif isinstance(node, ast.Call):
            parts = [(x, "number") for x in self._call(node)]
        else:
            raise InvalidExpression(f"Not allowed here: {(ast.get_source_segment(self.text, node) or type(node).__name__)[:60]}")
        if gives != wants:
            raise InvalidExpression("Compare two values, for example after == before - 1" if wants == "truth"
                                    else "The result of a comparison cannot be used as a number")
        for part, kind in parts:
            self.check(part, kind, depth + 1)

    def _constant(self, node: ast.Constant) -> None:
        source = ast.get_source_segment(self.text, node) or ""
        if not _NUMBER.fullmatch(source) or len(source) > MAX_DIGITS:
            raise InvalidExpression(f"Only plain numbers are allowed, not {source[:60]}")
        node.value = Decimal(source)  # type: ignore[assignment]  # from the text: 0.1 as a float is not 0.1

    def _call(self, node: ast.Call) -> list[ast.expr]:
        name = node.func.id if isinstance(node.func, ast.Name) else ""
        if name not in _ARGUMENTS:
            raise InvalidExpression(f"Only {', '.join(_ARGUMENTS)} can be called")
        low, high = _ARGUMENTS[name]
        if node.keywords or not low <= len(node.args) <= high:
            raise InvalidExpression(f"{name} has the wrong number of values")
        if name == "round" and len(node.args) == 2:
            places = node.args[1]
            if not isinstance(places, ast.Constant) or type(places.value) is not int or not 0 <= places.value <= MAX_PLACES:
                raise InvalidExpression(f"round takes a number of decimal places from 0 to {MAX_PLACES}")
        return node.args


def parse_expression(text: str, known: Iterable[str] | None = None) -> Expression:
    """Raises InvalidExpression with a sentence for people. `known`: the only names that may be used, if given."""
    text = " ".join((text or "").split())
    if not text:
        raise InvalidExpression("The expression is empty")
    if len(text) > MAX_TEXT:
        raise InvalidExpression(f"The expression is longer than {MAX_TEXT} characters")
    try:
        tree = ast.parse(text, mode="eval").body
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        raise InvalidExpression("The expression cannot be read. Use names, numbers, + - * / ( ), comparisons, and, or, not") from None
    checker = _Checker(text)
    checker.check(tree, "truth")
    if known is not None and (unknown := sorted(checker.names - set(known))):
        raise InvalidExpression(f"No earlier step captures {', '.join(unknown)}")
    return Expression(text, frozenset(checker.names), tree)


_DOTTED = re.compile(r"(?<![\w.])([A-Za-z_]\w*)\.(?=[A-Za-z_])")
ROUNDING = "0.0051"  # half of the smallest currency unit


def plain_names(text: str) -> str:
    """Business rules may write order.total. The language has plain names only, so this gives order__total."""
    while (changed := _DOTTED.sub(r"\1__", text)) != text:
        text = changed
    return text


def tolerant(text: str) -> str:
    """The same rule, where one equality accepts a rounding difference below one cent. Any other text stays as it is."""
    parse_expression(text)
    tree = ast.parse(" ".join(text.split()), mode="eval").body
    if not (isinstance(tree, ast.Compare) and len(tree.ops) == 1 and isinstance(tree.ops[0], ast.Eq)):
        return text
    return f"abs(({ast.unparse(tree.left)}) - ({ast.unparse(tree.comparators[0])})) < {ROUNDING}"
