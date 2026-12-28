"""A small common form of Python and JavaScript code, so that a guard is read in one way for both. Parsed, never executed.

Only what the rule reader needs is kept. Everything else becomes `Other`, which no rule may be derived from.
"""

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from .index import SourceFile, node_text, string_value


# ---------------------------------------------------------------- expressions
class Expr:
    def parts(self) -> list["Expr"]:
        return []


@dataclass
class Const(Expr):
    value: Any


@dataclass
class Name(Expr):
    id: str


@dataclass
class Attr(Expr):
    """a.b, a?.b and a["b"]"""

    base: Expr
    name: str

    def parts(self):
        return [self.base]


@dataclass
class Index(Expr):
    base: Expr
    index: Expr

    def parts(self):
        return [self.base, self.index]


@dataclass
class Call(Expr):
    func: Expr
    args: list[Expr]
    kwargs: dict[str, Expr] = field(default_factory=dict)

    def parts(self):
        return [self.func, *self.args, *self.kwargs.values()]


@dataclass
class Cmp(Expr):
    op: str  # == != < <= > >= in, not in
    left: Expr
    right: Expr

    def parts(self):
        return [self.left, self.right]


@dataclass
class Logic(Expr):
    op: str  # and | or
    items: list[Expr]

    def parts(self):
        return self.items


@dataclass
class Not(Expr):
    item: Expr

    def parts(self):
        return [self.item]


@dataclass
class Bin(Expr):
    op: str
    left: Expr
    right: Expr

    def parts(self):
        return [self.left, self.right]


@dataclass
class Seq(Expr):
    items: list[Expr]

    def parts(self):
        return self.items


@dataclass
class Map(Expr):
    pairs: list[tuple[Expr, Expr]]
    complete: bool = True  # False when something is spread into it

    def parts(self):
        return [x for p in self.pairs for x in p]

    def get(self, *names: str) -> Expr | None:
        return next((v for k, v in self.pairs if isinstance(k, Const) and k.value in names), None)


@dataclass
class Other(Expr):
    items: list[Expr] = field(default_factory=list)

    def parts(self):
        return self.items


# ---------------------------------------------------------------- statements
@dataclass
class Assign:
    target: Expr
    value: Expr
    line: int


@dataclass
class If:
    test: Expr
    body: list
    orelse: list
    line: int


@dataclass
class Exit:
    kind: str  # raise | return
    value: Expr | None
    line: int


@dataclass
class Do:
    value: Expr
    line: int


@dataclass
class Nested:
    """Runs only sometimes: a loop, a handler, a case."""

    body: list


@dataclass
class Function:
    file: SourceFile
    name: str
    line: int
    end: int
    params: dict[str, str]  # name -> annotation
    body: list
    owner: str = ""  # class
    marks: list[Expr] = field(default_factory=list)  # decorators
    symbol: str | None = None
    enclosing: int = 0  # line of the call that this function is an argument of


def walk(e: Expr | None) -> Iterator[Expr]:
    stack = [e] if e is not None else []
    while stack:
        x = stack.pop()
        yield x
        stack.extend(reversed(x.parts()))


def dotted(e: Expr | None) -> str:
    if isinstance(e, Name):
        return e.id
    if isinstance(e, Attr):
        base = dotted(e.base)
        return f"{base}.{e.name}" if base else e.name
    if isinstance(e, Call):
        return dotted(e.func)
    return ""


def text(e: Expr | None) -> str:
    return e.value if isinstance(e, Const) and isinstance(e.value, str) else ""


def number(e: Expr | None) -> float | None:
    if isinstance(e, Const) and isinstance(e.value, int | float) and not isinstance(e.value, bool):
        return float(e.value)
    # Decimal("0.01") and Number(5)
    if isinstance(e, Call) and dotted(e.func).split(".")[-1] in ("Decimal", "Number", "BigInt") and len(e.args) == 1:
        inner = e.args[0]
        if isinstance(inner, Const) and isinstance(inner.value, str) and re.fullmatch(r"-?\d+(\.\d+)?", inner.value):
            return float(inner.value)
        return number(inner)
    return None


def statements(body: list) -> Iterator[Any]:
    """Every statement at any depth, without nested functions."""
    for s in body:
        yield s
        if isinstance(s, If):
            yield from statements(s.body)
            yield from statements(s.orelse)
        elif isinstance(s, Nested):
            yield from statements(s.body)


def expressions(body: list) -> Iterator[Expr]:
    for s in statements(body):
        for e in ((s.target, s.value) if isinstance(s, Assign) else (s.test,) if isinstance(s, If) else
                  (s.value,) if isinstance(s, Exit | Do) else ()):
            yield from walk(e)


# ---------------------------------------------------------------- Python
_CMP = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.In: "in", ast.NotIn: "not in",
        ast.Is: "==", ast.IsNot: "!="}
_BIN = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}


def py_expr(n: ast.AST | None) -> Expr:
    if n is None:
        return Other()
    if isinstance(n, ast.Constant):
        return Const(n.value)
    if isinstance(n, ast.Name):
        return Name(n.id)
    if isinstance(n, ast.Attribute):
        return Attr(py_expr(n.value), n.attr)
    if isinstance(n, ast.Subscript):
        if isinstance(n.slice, ast.Constant) and isinstance(n.slice.value, str):
            return Attr(py_expr(n.value), n.slice.value)
        return Index(py_expr(n.value), py_expr(n.slice))
    if isinstance(n, ast.Call):
        return Call(py_expr(n.func), [py_expr(a) for a in n.args], {k.arg: py_expr(k.value) for k in n.keywords if k.arg})
    if isinstance(n, ast.Compare):
        chain, out = [n.left, *n.comparators], []
        for op, a, b in zip(n.ops, chain, chain[1:], strict=False):
            out.append(Cmp(_CMP[type(op)], py_expr(a), py_expr(b)))
        return out[0] if len(out) == 1 else Logic("and", out)
    if isinstance(n, ast.BoolOp):
        return Logic("and" if isinstance(n.op, ast.And) else "or", [py_expr(v) for v in n.values])
    if isinstance(n, ast.UnaryOp):
        inner = py_expr(n.operand)
        if isinstance(n.op, ast.Not):
            return Not(inner)
        if isinstance(n.op, ast.USub) and (v := number(inner)) is not None:
            return Const(-v)
        return Other([inner])
    if isinstance(n, ast.BinOp) and type(n.op) in _BIN:
        return Bin(_BIN[type(n.op)], py_expr(n.left), py_expr(n.right))
    if isinstance(n, ast.List | ast.Tuple | ast.Set):
        return Seq([py_expr(x) for x in n.elts])
    if isinstance(n, ast.Dict):
        return Map([(py_expr(k), py_expr(v)) for k, v in zip(n.keys, n.values, strict=True) if k is not None], None not in n.keys)
    if isinstance(n, ast.Await | ast.NamedExpr):
        return py_expr(n.value)
    return Other([py_expr(c) for c in ast.iter_child_nodes(n) if isinstance(c, ast.expr)])


def py_block(body: list[ast.stmt]) -> list:
    out: list = []
    for s in body:
        if isinstance(s, ast.Assign):
            out += [Assign(py_expr(t), py_expr(s.value), s.lineno) for t in s.targets]
        elif isinstance(s, ast.AnnAssign) and s.value is not None:
            out.append(Assign(py_expr(s.target), py_expr(s.value), s.lineno))
        elif isinstance(s, ast.AugAssign):
            out.append(Assign(py_expr(s.target), Other([py_expr(s.value)]), s.lineno))
        elif isinstance(s, ast.If):
            out.append(If(py_expr(s.test), py_block(s.body), py_block(s.orelse), s.lineno))
        elif isinstance(s, ast.Raise):
            out.append(Exit("raise", py_expr(s.exc) if s.exc else None, s.lineno))
        elif isinstance(s, ast.Return):
            out.append(Exit("return", py_expr(s.value) if s.value else None, s.lineno))
        elif isinstance(s, ast.Expr):
            out.append(Do(py_expr(s.value), s.lineno))
        elif isinstance(s, ast.With | ast.AsyncWith):
            out += [Assign(py_expr(i.optional_vars), py_expr(i.context_expr), s.lineno) for i in s.items if i.optional_vars]
            out += py_block(s.body)
        elif isinstance(s, ast.Try):
            out += py_block(s.body)
            out += [Nested(py_block(h.body)) for h in s.handlers]
            out += [*py_block(s.orelse), *py_block(s.finalbody)]
        elif isinstance(s, ast.For | ast.AsyncFor | ast.While):
            out.append(Nested(py_block([*s.body, *s.orelse])))
        elif isinstance(s, ast.Match):
            out += [Nested(py_block(c.body)) for c in s.cases]
    return out


def py_functions(f: SourceFile, tree: ast.Module) -> list[Function]:
    out: list[Function] = []
    ids = {s.id.split("::", 1)[1]: s.id for s in f.symbols}

    def visit(node: ast.AST, prefix: str, owner: str) -> None:
        for c in ast.iter_child_nodes(node):
            if isinstance(c, ast.FunctionDef | ast.AsyncFunctionDef):
                a = c.args
                params = {p.arg: ast.unparse(p.annotation) if p.annotation else "" for p in [*a.posonlyargs, *a.args, *a.kwonlyargs]}
                out.append(Function(f, c.name, c.lineno, c.end_lineno or c.lineno, params, py_block(c.body), owner,
                                    [py_expr(d) for d in c.decorator_list], ids.get(prefix + c.name)))
                visit(c, f"{prefix}{c.name}.", "")
            elif isinstance(c, ast.ClassDef):
                visit(c, f"{prefix}{c.name}.", c.name)
            else:
                visit(c, prefix, owner)

    visit(tree, "", "")
    return out


# ---------------------------------------------------------------- JavaScript and TypeScript
_JS_FUNCTIONS = {"arrow_function", "function_expression", "function", "function_declaration", "generator_function_declaration",
                 "generator_function", "method_definition"}
_JS_CMP = {"===": "==", "==": "==", "!==": "!=", "!=": "!=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}
_TRANSPARENT = {"parenthesized_expression", "await_expression", "as_expression", "satisfies_expression", "non_null_expression"}


def _children(node) -> list:
    return [c for c in node.named_children if c.type != "comment"] if node is not None else []


def js_expr(n) -> Expr:
    if n is None:
        return Other()
    t = n.type
    if t in _TRANSPARENT:
        inner = _children(n)
        return js_expr(inner[0]) if inner else Other()
    if t in ("identifier", "this", "shorthand_property_identifier", "property_identifier", "type_identifier"):
        return Name(node_text(n))
    if t == "string" or (t == "template_string" and not any(c.type == "template_substitution" for c in n.named_children)):
        return Const(string_value(n))
    if t == "number":
        try:
            raw = node_text(n).replace("_", "")
            return Const(int(raw, 0) if re.fullmatch(r"0[xX][0-9a-fA-F]+|0|[1-9]\d*", raw) else float(raw))
        except ValueError:
            return Other()
    if t in ("true", "false"):
        return Const(t == "true")
    if t in ("null", "undefined"):
        return Const(None)
    if t == "member_expression":
        return Attr(js_expr(n.child_by_field_name("object")), node_text(n.child_by_field_name("property")))
    if t == "subscript_expression":
        base, index = js_expr(n.child_by_field_name("object")), js_expr(n.child_by_field_name("index"))
        return Attr(base, index.value) if isinstance(index, Const) and isinstance(index.value, str) else Index(base, index)
    if t in ("call_expression", "new_expression"):
        func = js_expr(n.child_by_field_name("function" if t == "call_expression" else "constructor"))
        given = n.child_by_field_name("arguments")
        return Call(func, [js_expr(a) for a in _children(given)] if given is None or given.type == "arguments" else [js_expr(given)])
    if t == "binary_expression":
        op = node_text(n.child_by_field_name("operator"))
        left, right = js_expr(n.child_by_field_name("left")), js_expr(n.child_by_field_name("right"))
        if op in _JS_CMP:
            return Cmp(_JS_CMP[op], left, right)
        if op in ("&&", "||", "??"):
            kind = "and" if op == "&&" else "or"
            items = [*(left.items if isinstance(left, Logic) and left.op == kind else [left]),
                     *(right.items if isinstance(right, Logic) and right.op == kind else [right])]
            return Logic(kind, items)
        return Bin(op, left, right) if op in "+-*/" else Other([left, right])
    if t == "unary_expression":
        op, inner = node_text(n.child_by_field_name("operator")), js_expr(n.child_by_field_name("argument"))
        if op == "!":
            return Not(inner)
        if op == "-" and (v := number(inner)) is not None:
            return Const(-v)
        return inner if op == "+" else Other([inner])  # +x reads x as a number
    if t == "array":
        return Seq([js_expr(c) for c in _children(n)])
    if t == "object":
        pairs, complete = [], True
        for c in _children(n):
            if c.type == "pair":
                key = c.child_by_field_name("key")
                name = js_expr(key.named_children[0]) if key.type == "computed_property_name" and key.named_children else \
                    Const(string_value(key) if key.type == "string" else node_text(key))
                pairs.append((name, js_expr(c.child_by_field_name("value"))))
            elif c.type == "shorthand_property_identifier":
                pairs.append((Const(node_text(c)), Name(node_text(c))))
            else:
                complete = False
        return Map(pairs, complete)
    if t in _JS_FUNCTIONS or t == "class":
        return Other()
    return Other([js_expr(c) for c in _children(n)])


def _js_assign(target, value: Expr, line: int) -> list:
    if target is None:
        return []
    if target.type == "object_pattern":  # const { quantity, note: text = "" } = req.body
        out = []
        for c in _children(target):
            if c.type == "shorthand_property_identifier_pattern":
                out.append(Assign(Name(node_text(c)), Attr(value, node_text(c)), line))
            elif c.type == "object_assignment_pattern":
                left = c.child_by_field_name("left")
                if left is not None and left.type == "shorthand_property_identifier_pattern":
                    default = js_expr(c.child_by_field_name("right"))
                    out.append(Assign(Name(node_text(left)), Logic("or", [Attr(value, node_text(left)), default]), line))
            elif c.type == "pair_pattern":
                key, inner = c.child_by_field_name("key"), c.child_by_field_name("value")
                if inner is not None and inner.type == "identifier":
                    out.append(Assign(Name(node_text(inner)), Attr(value, node_text(key).strip("'\"")), line))
        return out
    return [Assign(js_expr(target), value, line)]


def js_block(nodes: list) -> list:
    out: list = []
    for s in nodes:
        line, t = s.start_point[0] + 1, s.type
        if t in ("lexical_declaration", "variable_declaration"):
            for d in s.named_children:
                if d.type == "variable_declarator" and d.child_by_field_name("value") is not None:
                    out += _js_assign(d.child_by_field_name("name"), js_expr(d.child_by_field_name("value")), line)
        elif t == "expression_statement":
            for e in _children(s)[:1]:
                if e.type == "assignment_expression":
                    out += _js_assign(e.child_by_field_name("left"), js_expr(e.child_by_field_name("right")), line)
                elif e.type in ("augmented_assignment_expression", "update_expression"):
                    target = e.child_by_field_name("left") or e.child_by_field_name("argument")
                    out.append(Assign(js_expr(target), Other(), line))
                else:
                    out.append(Do(js_expr(e), line))
        elif t == "if_statement":
            alternative = s.child_by_field_name("alternative")
            out.append(If(js_expr(s.child_by_field_name("condition")), js_block([s.child_by_field_name("consequence")]),
                          js_block(_children(alternative)) if alternative is not None else [], line))
        elif t == "throw_statement":
            out.append(Exit("raise", js_expr(_children(s)[0]) if _children(s) else None, line))
        elif t == "return_statement":
            out.append(Exit("return", js_expr(_children(s)[0]) if _children(s) else None, line))
        elif t == "statement_block":
            out += js_block(_children(s))
        elif t == "try_statement":
            out += js_block(_children(s.child_by_field_name("body")))
            handler, final = s.child_by_field_name("handler"), s.child_by_field_name("finalizer")
            if handler is not None:
                out.append(Nested(js_block(_children(handler.child_by_field_name("body")))))
            if final is not None:
                out += js_block(_children(final))
        elif t in ("for_statement", "for_in_statement", "while_statement", "do_statement"):
            body = s.child_by_field_name("body")
            out.append(Nested(js_block([body]) if body is not None else []))
        elif t == "switch_statement":
            body = s.child_by_field_name("body")
            for case in _children(body):
                first = case.child_by_field_name("value")
                out.append(Nested(js_block([c for c in _children(case) if c != first])))
    return out


def js_functions(f: SourceFile) -> list[Function]:
    out: list[Function] = []
    ids: dict[tuple[int, str], str] = {(s.ref.line_start, s.name): s.id for s in f.symbols}
    stack = [(f.tree.root_node, "")]
    while stack:
        n, owner = stack.pop()
        if n.type in ("class_declaration", "abstract_class_declaration", "class"):
            owner = node_text(n.child_by_field_name("name"))
        elif n.type in _JS_FUNCTIONS and (body := n.child_by_field_name("body")) is not None:
            out.append(_js_function(f, n, body, owner if n.type == "method_definition" else "", ids))
        stack.extend((c, owner) for c in reversed(n.named_children))
    return out


def _js_function(f: SourceFile, n, body, owner: str, ids: dict) -> Function:
    name, line, enclosing = node_text(n.child_by_field_name("name")), n.start_point[0] + 1, 0
    parent = n.parent
    while parent is not None and parent.type in ("arguments", "call_expression", "parenthesized_expression"):
        if parent.type == "call_expression":  # memo(() => ...), router.post("/x", async (req, res) => ...)
            enclosing = parent.start_point[0] + 1
        parent = parent.parent
    if not name and parent is not None and parent.type == "variable_declarator":
        name, line = node_text(parent.child_by_field_name("name")), parent.start_point[0] + 1
    params = {}
    declared = n.child_by_field_name("parameters")
    for p in _children(declared) if declared is not None else _children_of(n.child_by_field_name("parameter")):
        pattern = p.child_by_field_name("pattern") or (p.child_by_field_name("left") if p.type == "assignment_pattern" else p)
        kind = node_text(p.child_by_field_name("type")).lstrip(": ") if p.type in ("required_parameter", "optional_parameter") else ""
        if pattern is not None and pattern.type == "identifier":
            marks = " ".join(node_text(d) for d in p.named_children if d.type == "decorator")
            params[node_text(pattern)] = f"{marks} {kind}".strip()
    block = js_block(_children(body)) if body.type == "statement_block" else [Exit("return", js_expr(body), line)]
    return Function(f, name, line, n.end_point[0] + 1, params, block, owner, [], ids.get((line, name)), enclosing)


def _children_of(node) -> list:
    return [node] if node is not None else []


def js_toplevel(f: SourceFile) -> list:
    """Statements of the module, also the exported ones."""
    nodes = []
    for n in _children(f.tree.root_node):
        if n.type == "export_statement":
            d = n.child_by_field_name("declaration")
            n = d if d is not None else n
        nodes.append(n)
    return js_block(nodes)
