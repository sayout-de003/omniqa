"""Rules that code declares: Pydantic, Django, SQLAlchemy, marshmallow, Zod, Joi, Yup, class-validator, TypeORM, Mongoose, Sequelize,
SQL, Prisma, Java Bean Validation, C# data annotations, Go validator tags and Laravel validation."""

import ast
import re

from omniqa_contracts.enums import Confidence
from omniqa_contracts.naming import entity_name, field_name, resource

from .csharp_code import attributes
from .extractor import descend, literal, named
from .index import SourceFile, _descend, node_text
from .java_code import annotations
from .rules_base import Bounds, Facts, is_status, literal_values, py_name
from .rules_ir import (
    Assign,
    Attr,
    Call,
    Const,
    Do,
    Exit,
    Expr,
    Map,
    Name,
    Seq,
    dotted,
    expressions,
    js_expr,
    number,
    py_expr,
    text,
    walk,
)
from .schemas_code import _TABLE, _balanced, _split

_ANSWER = re.compile(r"(Out|Response|Read|Public|Result|Reply|View)$")
_CONFIG = re.compile(r"(?i)(settings?|config|configuration|env|environment|options?)(schema)?$")
_KEYWORDS = {"ge": ">=", "gt": ">", "le": "<=", "lt": "<", "min_value": ">=", "max_value": "<="}
_LENGTHS = {"min_length": ">=", "max_length": "<=", "min_items": ">=", "max_items": "<="}
_TYPES = {"PositiveInt": (">=", 1), "NonNegativeInt": (">=", 0), "NegativeInt": ("<=", -1), "NonPositiveInt": ("<=", 0),
          "PositiveFloat": (">", 0), "NonNegativeFloat": (">=", 0)}
_VALIDATORS = {"MinValueValidator": (">=", "value"), "MaxValueValidator": ("<=", "value"), "MinLengthValidator": (">=", "length"),
               "MaxLengthValidator": ("<=", "length"), "Ge": (">=", "value"), "Gt": (">", "value"), "Le": ("<=", "value"),
               "Lt": ("<", "value"), "MinLen": (">=", "length"), "MaxLen": ("<=", "length")}
_NUM = r"'?(-?\d+(?:\.\d+)?)'?"
_COL = r"[\"`\[]?(\w+)[\"`\]]?"
_FLIP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "=": "="}


# ---------------------------------------------------------------- CHECK constraints
def _bare(s: str) -> str:
    s = s.strip()
    while s.startswith("(") and s.count("(") > s.count(")"):
        s = s[1:].strip()
    while s.endswith(")") and s.count(")") > s.count("("):
        s = s[:-1].strip()
    while s.startswith("(") and _balanced(s, 0) == len(s) - 1:
        s = s[1:-1].strip()
    return s


def check_facts(condition: str) -> list[tuple]:
    """(bound, column, op, number, value or length), (relative, column, op, column) and (states, column, values) of a CHECK.
    A part that is not understood is left out. A condition with OR says nothing certain about one column."""
    s = _bare(re.sub(r"::[a-z]+(?: varying)?(?:\(\d+\))?(?:\[\])?", "", re.sub(r"\s+", " ", condition), flags=re.I))
    if m := re.match(rf"\(?{_COL} is null\)? or (.+)$", s, re.I):
        s = _bare(m[2])
    if re.search(r"(?i)\b(or|case)\b", re.sub(r"'[^']*'", "''", s)):
        return []
    s = re.sub(rf"(?i)\bbetween\s+{_NUM}\s+and\s+{_NUM}", r"between \1 ~ \2", s)
    out: list[tuple] = []
    for part in re.split(r"(?i)\s+and\s+", s):
        part = _bare(part)
        if m := re.fullmatch(rf"{_COL} between (\S+) ~ (\S+)", part, re.I):
            out += [("bound", m[1], ">=", float(m[2]), "value"), ("bound", m[1], "<=", float(m[3]), "value")]
        elif m := re.fullmatch(rf"(?:char_|character_)?(?:length|len)\s*\(\s*{_COL}\s*\) ?(<=|>=|<|>) ?{_NUM}", part, re.I):
            out.append(("bound", m[1], m[2], float(m[3]), "length"))
        elif m := re.fullmatch(rf"{_COL} ?(<=|>=|<|>) ?{_NUM}", part):
            out.append(("bound", m[1], m[2], float(m[3]), "value"))
        elif m := re.fullmatch(rf"{_NUM} ?(<=|>=|<|>) ?{_COL}", part):
            out.append(("bound", m[3], _FLIP[m[2]], float(m[1]), "value"))
        elif m := re.fullmatch(rf"{_COL} ?(<=|<|>=|>) ?{_COL}", part):
            a, op, b = m[1], m[2], m[3]
            out.append(("relative", a, op, b) if op in ("<", "<=") else ("relative", b, _FLIP[op], a))
        elif m := re.fullmatch(rf"{_COL} (?:in ?\((.*)\)|= ?any ?\(\(?array ?\[(.*)\]\)?\))", part, re.I):
            given = m[2] or m[3]
            values = re.findall(r"'([^']*)'", given)
            if values and not re.sub(r"'[^']*'|[\s,]", "", given):
                out.append(("states", m[1], values))
    return out


class Declared(Facts):
    # ------------------------------------------------------------ what every reader uses
    def _bounds(self, entity: str, name: str, origin: str, items: list[tuple[str, float, str]], f: SourceFile, line: int, *,
                symbol: str | None = None, confidence=Confidence.HIGH, integer: bool = False) -> None:
        for of in ("value", "length"):
            own = [(op, float(v)) for op, v, kind in items if kind == of]
            if own:
                self.limit(Bounds(entity, name, origin, f, line, symbol, confidence, of, integer, own))

    def _check(self, entity: str, condition: str, origin: str, f: SourceFile, line: int, symbol: str | None) -> None:
        by_column: dict[str, list] = {}
        for fact in check_facts(condition):
            if fact[0] == "bound":
                by_column.setdefault(fact[1], []).append(fact[2:])
            elif fact[0] == "relative":
                self.limit(Bounds(entity, fact[1], origin, f, line, symbol, Confidence.HIGH, items=[(fact[2], 0.0)]),
                           max_expression=f"{entity}.{fact[3]}")
            else:
                self.status(entity, fact[1], fact[2], None, f, line, symbol=symbol, persisted=True)
        for column, items in by_column.items():
            self._bounds(entity, column, origin, items, f, line, symbol=symbol)

    def declared(self) -> None:
        self._python_classes()
        for f in self.js_files:
            self._js_schemas(f)
            if any(m in ("class-validator", "typeorm") for m in f.modules):
                self._js_classes(f)
        self._sql()
        for f in self.repo.of("prisma"):
            if self.product(f.path):
                self._prisma(f)
        for language, read in (("java", self._java), ("csharp", self._csharp), ("go", self._go), ("php", self._laravel)):
            for f in self.repo.of(language):
                if f.tree is not None and self.product(f.path) and not f.path.endswith(("_test.go", "Test.java", "Tests.cs", "Test.php")):
                    read(f)

    # ------------------------------------------------------------ Python
    def _python_classes(self) -> None:
        self.inputs = self._request_classes()
        for name, defined in sorted(self.classes.items()):
            for f, cls in defined:
                kind = self._kind(name, cls)
                if kind in ("pydantic", "form", "marshmallow"):
                    if (_ANSWER.search(name) and name not in self.inputs) or _CONFIG.search(name):
                        continue
                    self._python_class(f, cls, kind)
                elif kind in ("django", "sqlalchemy", "sqlmodel"):
                    self._python_class(f, cls, kind)
                    self._table_constraints(f, cls)

    def _kind(self, name: str, cls: ast.ClassDef, seen: tuple[str, ...] = ()) -> str:
        if any(isinstance(b, ast.Assign) and isinstance(b.targets[0], ast.Name) and b.targets[0].id == "__tablename__" for b in cls.body):
            return "sqlalchemy"
        if any(k.arg == "table" and isinstance(k.value, ast.Constant) and k.value.value for k in cls.keywords):
            return "sqlmodel"
        for b in cls.bases:
            base = py_name(b)
            full = ast.unparse(b)
            if base == "BaseSettings":
                return "settings"
            if base in ("BaseModel", "SQLModel"):
                return "pydantic"
            if full in ("models.Model", "Model") and base == "Model" and "django" in " ".join(
                    m for f, c in self.classes.get(name, ()) if c is cls for m in f.modules):
                return "django"
            if base in ("Form", "ModelForm", "Serializer", "ModelSerializer", "HyperlinkedModelSerializer"):
                return "form"
            if base in ("Schema", "SQLAlchemyAutoSchema"):
                return "marshmallow"
            parents = self.classes.get(base, ())
            if len(parents) == 1 and base not in seen and len(seen) < 8:
                kind = self._kind(base, parents[0][1], (*seen, name))
                if kind == "sqlalchemy":  # single-table inheritance; the parent carries the table
                    return ""
                if kind:
                    return "pydantic" if kind == "sqlmodel" else kind
        return ""

    def _request_classes(self) -> set[str]:
        """Classes that a route takes as its input, with their parents and the classes inside them."""
        handlers = {r.handler for r in self.routes if r.handler}
        todo = {w for fn in self.functions if fn.symbol in handlers for a in fn.params.values() for w in re.findall(r"\w+", a)}
        for fn in self.functions:  # serializer_class(data=request.data), OrderForm(request.POST), Schema().load(...)
            for e in expressions(fn.body) if fn.symbol in handlers or fn.owner else ():
                if isinstance(e, Call) and re.search(r"(Form|Serializer|Schema)$", dotted(e.func).removesuffix(".load")):
                    todo.add(dotted(e.func).removesuffix(".load").split(".")[-1])
        for defined in self.classes.values():  # serializer_class = OrderSerializer
            for _, cls in defined:
                todo |= {py_name(b.value) for b in cls.body if isinstance(b, ast.Assign) and isinstance(b.targets[0], ast.Name)
                         and b.targets[0].id in ("serializer_class", "form_class")}
        found: set[str] = set()
        while todo:
            name = todo.pop()
            if name in found or name not in self.classes:
                continue
            found.add(name)
            for _, cls in self.classes[name]:
                todo |= {py_name(b) for b in cls.bases}
                todo |= {w for b in cls.body if isinstance(b, ast.AnnAssign) for w in re.findall(r"\w+", ast.unparse(b.annotation))}
        return found

    def _annotation(self, n: ast.AST | None) -> tuple[ast.AST | None, list[ast.AST], bool]:
        """(type, constraints written beside it, may be None)"""
        marks: list[ast.AST] = []
        optional = False
        for _ in range(6):
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr):
                sides = [x for x in (n.left, n.right) if not (isinstance(x, ast.Constant) and x.value is None)]
                if len(sides) != 1:
                    return n, marks, optional
                n, optional = sides[0], True
            elif isinstance(n, ast.Subscript) and py_name(n) == "Optional":
                n, optional = n.slice, True
            elif isinstance(n, ast.Subscript) and py_name(n) == "Annotated" and isinstance(n.slice, ast.Tuple):
                marks += n.slice.elts[1:]
                n = n.slice.elts[0]
            elif isinstance(n, ast.Subscript) and py_name(n) in ("Mapped", "Required"):
                n = n.slice
            else:
                break
        return n, marks, optional

    def _call_bounds(self, c: Call, f: SourceFile) -> list[tuple[str, float, str]]:
        out = []
        for key, op in _KEYWORDS.items():
            if (v := self.num(c.kwargs.get(key), f)) is not None:
                out.append((op, v, "value"))
        for key, op in _LENGTHS.items():
            if (v := self.num(c.kwargs.get(key), f)) is not None:
                out.append((op, v, "length"))
        name = dotted(c.func).split(".")[-1]
        if name in _VALIDATORS and c.args and (v := self.num(c.args[0], f)) is not None:
            out.append((_VALIDATORS[name][0], v, _VALIDATORS[name][1]))
        if name in ("Range", "Length"):  # marshmallow
            of = "value" if name == "Range" else "length"
            open_ends = "min_inclusive" in c.kwargs or "max_inclusive" in c.kwargs
            for key, op in (("min", ">="), ("max", "<=")):
                if not open_ends and (v := self.num(c.kwargs.get(key), f)) is not None:
                    out.append((op, v, of))
        for key in ("validators", "validate"):
            given = c.kwargs.get(key)
            for x in given.items if isinstance(given, Seq) else [given] if given else []:
                if isinstance(x, Call):
                    out += self._call_bounds(x, f)
        return out

    def _python_class(self, f: SourceFile, cls: ast.ClassDef, kind: str) -> None:
        entity, table = entity_name(cls.name), kind in ("django", "sqlalchemy", "sqlmodel")
        used = cls.name in self.inputs
        confidence = Confidence.HIGH if table or used else Confidence.MEDIUM
        for b in cls.body:
            if isinstance(b, ast.AnnAssign) and isinstance(b.target, ast.Name):
                name, value, hint = b.target.id, b.value, b.annotation
            elif isinstance(b, ast.Assign) and isinstance(b.targets[0], ast.Name):
                name, value, hint = b.targets[0].id, b.value, None
            else:
                continue
            if name.startswith("_") or name == "model_config" or (hint is None and not isinstance(value, ast.Call)):
                continue
            base, marks, optional = self._annotation(hint)
            given = py_expr(value) if value is not None else None
            call = given if isinstance(given, Call) else None
            factory = dotted(call.func).split(".")[-1] if call else ""
            if factory in ("relationship", "Relationship", "property", "computed_field", "SerializerMethodField", "Method", "Function"):
                continue
            calls = [x for x in [*(py_expr(x) for x in marks), py_expr(base) if isinstance(base, ast.Call) else None, call] if isinstance(x, Call)]
            type_name = py_name(base) if base is not None else ""
            integer = type_name in ("int", "PositiveInt", "NonNegativeInt", "conint") or "Integer" in factory or factory == "Int" or any(
                dotted(a).split(".")[-1] in ("Integer", "BigInteger", "SmallInteger") for c in calls for a in c.args)
            items = [x for c in calls for x in self._call_bounds(c, f)]
            if type_name in _TYPES:
                items.append((*_TYPES[type_name], "value"))
            if re.fullmatch(r"Positive\w*IntegerField", factory):
                items.append((">=", 0, "value"))
            for c in calls:
                for a in c.args if table else ():
                    if isinstance(a, Call) and dotted(a.func).split(".")[-1] in ("String", "VARCHAR", "Unicode") and a.args \
                            and (v := number(a.args[0])) is not None:
                        items.append(("<=", v, "length"))
                    if isinstance(a, Call) and dotted(a.func).split(".")[-1] == "CheckConstraint" and a.args and text(a.args[0]):
                        self._check(entity, text(a.args[0]), cls.name, f, b.lineno, cls.name)
            foreign = "ForeignKey" in factory or any(isinstance(x, Call) and "ForeignKey" in dotted(x.func) for c in calls for x in walk(c))
            if not foreign:
                self._bounds(entity, name, cls.name, items, f, b.lineno, symbol=cls.name, confidence=confidence, integer=integer)
            true = {k for c in calls for k, v in c.kwargs.items() if isinstance(v, Const) and v.value is True}
            if table and "unique" in true:
                self.unique(entity, [name], f, b.lineno, symbol=cls.name)
            if is_status(name):
                self._python_states(entity, name, base, call, f, b.lineno, cls.name, table)
            if used and self._python_required(kind, value, call, calls, optional):
                self.required(entity, name, cls.name, f, b.lineno, symbol=cls.name)

    @staticmethod
    def _python_required(kind: str, value, call: Call | None, calls: list[Call], optional: bool) -> bool:
        """Only for classes that hold the input of a request. A NOT NULL column may well be filled by the server."""
        if any({"default", "default_factory"} & c.kwargs.keys() for c in calls):
            return False
        if kind == "pydantic":
            # A type that allows null still has to be sent, but a visitor can leave the field empty.
            if optional:
                return False
            ellipsis = call is not None and call.args[:1] == [Const(...)]
            bare = call is not None and dotted(call.func).split(".")[-1] == "Field" and not call.args
            return value is None or ellipsis or bare
        flags = {k: v.value for c in calls for k, v in c.kwargs.items() if isinstance(v, Const)}
        if flags.get("read_only") or flags.get("dump_only"):
            return False
        return call is not None and flags.get("required", kind == "form") is True and \
            dotted(call.func).split(".")[-1] not in ("BooleanField", "HiddenField")

    def _python_states(self, entity: str, name: str, base, call: Call | None, f: SourceFile, line: int, symbol: str, table: bool) -> None:
        values = literal_values(base)
        words_ = [py_name(base)] if base is not None else []
        given = [*call.args, *call.kwargs.values()] if call else []
        for x in given:
            for y in walk(x):
                if isinstance(y, Call) and dotted(y.func).split(".")[-1] == "Enum":
                    values = values or [text(a) for a in y.args if text(a)]
                    words_ += [dotted(a).split(".")[-1] for a in y.args]
        choices = call.kwargs.get("choices") if call else None
        if isinstance(choices, Name):
            choices = next((s.value for s in self.top.get(f.path, ()) if isinstance(s, Assign) and s.target == choices), choices)
        if isinstance(choices, Attr) and choices.name == "choices":
            words_.append(dotted(choices.base).split(".")[-1])
        elif isinstance(choices, Seq):
            found = [self.state(x.items[0] if isinstance(x, Seq) and x.items else x, f) for x in choices.items]
            values = values or [x for x in found if x] if None not in found else values
        members = next((m for w in words_ if (m := self.enums.get(w))), None)
        values = values or list((members or {}).values())
        initial = None
        if call is None:
            initial = None
        else:
            initial = next((s for k in ("default", "server_default") if (s := self.state(call.kwargs.get(k), f))), None)
        self.status(entity, name, values, initial, f, line, symbol=symbol, persisted=table)

    def _table_constraints(self, f: SourceFile, cls: ast.ClassDef) -> None:
        entity = entity_name(cls.name)
        for b in cls.body:
            if isinstance(b, ast.Assign) and isinstance(b.targets[0], ast.Name) and b.targets[0].id == "__table_args__":
                scope = [b]
            elif isinstance(b, ast.ClassDef) and b.name == "Meta":
                scope = [x for x in b.body if isinstance(x, ast.Assign) and isinstance(x.targets[0], ast.Name)
                         and x.targets[0].id in ("constraints", "unique_together", "indexes")]
            else:
                continue
            for s in scope:
                target = s.targets[0].id
                if target == "unique_together":
                    v = py_expr(s.value)
                    groups = v.items if isinstance(v, Seq) and v.items and isinstance(v.items[0], Seq) else [v]
                    for g in groups:
                        if isinstance(g, Seq) and all(text(x) for x in g.items):
                            self.unique(entity, [text(x) for x in g.items], f, s.lineno, symbol=cls.name)
                    continue
                for c in walk(py_expr(s.value)):
                    if not isinstance(c, Call):
                        continue
                    name = dotted(c.func).split(".")[-1]
                    conditional = any(k in c.kwargs for k in ("condition", "postgresql_where", "sqlite_where", "expressions"))
                    if name == "UniqueConstraint" and not conditional:
                        fields = c.kwargs.get("fields")
                        columns = fields.items if isinstance(fields, Seq) else c.args
                        if columns and all(text(x) for x in columns):
                            self.unique(entity, [text(x) for x in columns], f, s.lineno, symbol=cls.name)
                    elif name == "Index" and not conditional and c.kwargs.get("unique") == Const(True) and all(text(x) for x in c.args):
                        self.unique(entity, [text(x) for x in c.args[1:]], f, s.lineno, symbol=cls.name)
                    elif name == "CheckConstraint":
                        if c.args and text(c.args[0]):
                            self._check(entity, text(c.args[0]), cls.name, f, s.lineno, cls.name)
                        else:
                            self._django_check(entity, c.kwargs.get("condition") or c.kwargs.get("check"), f, s.lineno, cls.name)

    def _django_check(self, entity: str, q: Expr | None, f: SourceFile, line: int, symbol: str) -> None:
        """Q(price__gte=0), also Q(...) with several conditions. Anything joined with | or ~ is left out."""
        if not (isinstance(q, Call) and dotted(q.func).split(".")[-1] == "Q" and not q.args):
            return
        ops = {"gte": ">=", "gt": ">", "lte": "<=", "lt": "<"}
        for key, v in q.kwargs.items():
            name, _, op = key.rpartition("__")
            if op in ops and "__" not in name and (n := self.num(v, f)) is not None:
                self._bounds(entity, name, symbol, [(ops[op], n, "value")], f, line, symbol=symbol)
            elif op in ("lt", "lte") and isinstance(v, Call) and dotted(v.func).split(".")[-1] == "F" and v.args and text(v.args[0]):
                self.limit(Bounds(entity, name, symbol, f, line, symbol, Confidence.HIGH, items=[(ops[op], 0.0)]),
                           max_expression=f"{entity}.{text(v.args[0])}")
            elif op == "in" and (values := self.state_list(v, f)):
                self.status(entity, name, values, None, f, line, symbol=symbol, persisted=True)

    # ------------------------------------------------------------ Zod, Joi, Yup, Mongoose, Sequelize
    def _js_schemas(self, f: SourceFile) -> None:
        library = next((m for m in f.modules if re.fullmatch(r"zod(/.*)?|joi|@hapi/joi|yup", m)), None)
        database = any(m in ("mongoose", "sequelize") for m in f.modules)
        if not library and not database:
            return
        models: dict[str, str] = {}
        body = self.top[f.path]
        for s in body:
            e = s.value if isinstance(s, Assign | Do | Exit) else None
            for c in walk(e):
                if isinstance(c, Call) and dotted(c.func).split(".")[-1] == "model" and len(c.args) > 1 and text(c.args[0]) and dotted(c.args[1]):
                    models[dotted(c.args[1])] = text(c.args[0])
        for s in body:
            if isinstance(s, Assign) and isinstance(s.target, Name):
                name = s.target.id
                if library and (pairs := object_fields(s.value)) is not None and not _CONFIG.search(name) and not _ANSWER.search(
                        re.sub(r"(?i)schema$", "", name)):
                    self._validation(f, name, pairs, "zod" if library.startswith("zod") else "other", s.line)
            for c in walk(s.value if isinstance(s, Assign | Do) else None) if database else ():
                if not isinstance(c, Call):
                    continue
                last = dotted(c.func).split(".")[-1]
                if last == "Schema" and c.args and isinstance(c.args[0], Map) and isinstance(s, Assign):
                    self._columns(f, models.get(dotted(s.target), dotted(s.target)), c.args[0], s.line)
                elif last == "define" and len(c.args) > 1 and text(c.args[0]) and isinstance(c.args[1], Map):
                    self._columns(f, text(c.args[0]), c.args[1], s.line)
                elif last == "init" and c.args and isinstance(c.args[0], Map) and isinstance(c.func, Attr) and "sequelize" in f.modules:
                    self._columns(f, dotted(c.func.base), c.args[0], s.line)

    def _checks_input(self, name: str) -> bool:
        """Some code gives request data to this schema, directly or through a validating middleware."""
        if not hasattr(self, "_used_schemas"):
            self._used_schemas: set[str] = set()
            for f in self.js_files:
                for c in _descend(f.tree.root_node, {"call_expression"}):
                    e = js_expr(c)
                    if not isinstance(e, Call):
                        continue
                    base, _, last = dotted(e.func).rpartition(".")
                    if last in ("parse", "safeParse", "parseAsync", "safeParseAsync", "validate", "validateAsync", "validateSync") and e.args and re.search(
                            r"(^|\.)((req|request|c\.req|event)\.(body|json)|body|formData|payload)$", dotted(e.args[0])):
                        self._used_schemas.add(base.split(".")[-1])
                    if re.search(r"(?i)valid|celebrate|(^|\.)input$", dotted(e.func)):
                        self._used_schemas |= {dotted(x) for a in e.args for x in walk(a) if isinstance(x, Name)}
        return name in self._used_schemas

    def _validation(self, f: SourceFile, name: str, fields: dict[str, Expr], library: str, line: int) -> None:
        entity, used = entity_name(name), self._checks_input(name)
        confidence = Confidence.HIGH if used else Confidence.MEDIUM
        for key, value in fields.items():
            calls = chain(value)
            names = [n for n, _ in calls]
            stop = next((i for i, n in enumerate(names) if n in ("or", "union", "alternatives", "transform", "pipe", "preprocess", "when", "superRefine")),
                        len(names))
            if stop < len(names) and names[stop] in ("or", "union", "alternatives", "when", "preprocess"):
                continue
            kind = next((n for n in names[:stop] if n in ("number", "string", "array", "enum", "nativeEnum", "bigint", "date", "object", "record")), "")
            kind = kind or ("number" if "int" in names else "")
            items, integer = [], "int" in names or "integer" in names
            for n, args in calls[:stop]:
                v = self.num(args[0], f) if args else None
                if kind in ("number", "bigint"):
                    op = {"min": ">=", "gte": ">=", "max": "<=", "lte": "<=", "gt": ">", "lt": "<", "greater": ">", "less": "<",
                          "moreThan": ">", "lessThan": "<"}.get(n)
                    if op and v is not None:
                        items.append((op, v, "value"))
                    elif n in ("positive", "nonnegative", "negative", "nonpositive") and not (args and v is not None):
                        items.append(({"positive": ">", "nonnegative": ">=", "negative": "<", "nonpositive": "<="}[n], 0, "value"))
                elif kind in ("string", "array"):
                    if n == "nonempty":
                        items.append((">=", 1, "length"))
                    elif v is not None and n in ("min", "max", "length"):
                        items += [(op, v, "length") for op in {"min": (">=",), "max": ("<=",), "length": (">=", "<=")}[n]]
            self._bounds(entity, key, name, items, f, line, symbol=name, confidence=confidence, integer=integer)
            if is_status(key):
                args = next((a for n, a in calls if n in ("enum", "nativeEnum", "valid", "oneOf")), [])
                first = args[0] if args else None
                members = self.enums.get(dotted(first).split(".")[-1]) if first is not None else None
                values = self.state_list(first if isinstance(first, Seq) else Seq(args), f) or list((members or {}).values())
                self.status(entity, key, values, None, f, line, symbol=name)
            loose = {"optional", "nullish", "default", "nullable", "catch", "notRequired", "allow", "forbidden", "any", "unknown"} & set(names)
            if used and kind and not loose and (library == "zod" or "required" in names):
                self.required(entity, key, name, f, line, symbol=name)

    def _columns(self, f: SourceFile, model: str, fields: Map, line: int) -> None:
        entity = entity_name(re.sub(r"(?i)schema$", "", model) or model)
        for key, value in fields.pairs:
            name = text(key)
            if not name or not isinstance(value, Map):
                continue
            rules = value.get("validate")
            sources = [value, rules] if isinstance(rules, Map) else [value]
            kind = dotted(value.get("type")).split(".")[-1]

            def first(option: str, sources=sources) -> Expr | None:  # min: [1, "Too small"]
                v = next((x for s in sources if (x := s.get(option)) is not None), None)
                v = v.get("args") or v if isinstance(v, Map) else v
                return v.items[0] if isinstance(v, Seq) and v.items else v

            items = []
            for option, op, of in (("min", ">=", "value"), ("max", "<=", "value"), ("minlength", ">=", "length"), ("minLength", ">=", "length"),
                                   ("maxlength", "<=", "length"), ("maxLength", "<=", "length")):
                if (v := self.num(first(option), f)) is not None and kind != "Date":
                    items.append((op, v, of))
            self._bounds(entity, name, model, items, f, line, symbol=model)
            if first("unique") == Const(True):
                self.unique(entity, [name], f, line, symbol=model)
            if is_status(name):
                given = value.get("enum")
                given = given.get("values") if isinstance(given, Map) else given
                if isinstance(given, Call) and dotted(given.func) == "Object.values" and given.args:
                    given = given.args[0]
                members = self.enums.get(dotted(given).split(".")[-1]) if given is not None else None
                values = self.state_list(given, f) or list((members or {}).values())
                self.status(entity, name, values, self.state(value.get("default", "defaultValue"), f), f, line, symbol=model, persisted=True)

    # ------------------------------------------------------------ class-validator, TypeORM
    def _js_classes(self, f: SourceFile) -> None:
        bodies = {m for g in self.js_files for m in re.findall(r"@Body\([^)]*\)\s*\w+\s*:\s*(\w+)", g.text)}
        for cls in _descend(f.tree.root_node, {"class_declaration", "abstract_class_declaration"}):
            name = node_text(cls.child_by_field_name("name"))
            entity, table = entity_name(name), False
            above = [*cls.named_children, *(cls.parent.named_children if cls.parent is not None and cls.parent.type == "export_statement" else ())]
            for d in (js_expr(x.named_children[0]) for x in above if x.type == "decorator" and x.named_children):
                last = dotted(d).split(".")[-1]
                table = table or last == "Entity"
                if last == "Unique" and isinstance(d, Call):
                    columns = next((a.items for a in d.args if isinstance(a, Seq)), [])
                    if columns and all(text(x) for x in columns):
                        self.unique(entity, [text(x) for x in columns], f, cls.start_point[0] + 1, symbol=name)
            if _ANSWER.search(re.sub(r"Dto$", "", name)) or _CONFIG.search(name):
                continue
            pending: list = []
            body = cls.child_by_field_name("body")
            for c in body.named_children if body is not None else ():
                if c.type == "decorator":  # some versions of the grammar put them beside the field
                    pending.append(c)
                    continue
                if c.type == "public_field_definition":
                    marks = [js_expr(d.named_children[0]) for d in [*pending, *(x for x in c.named_children if x.type == "decorator")] if d.named_children]
                    self._js_field(f, entity, name, c, [m for m in marks if isinstance(m, Call)], name in bodies)
                if c.type != "comment":
                    pending = []

    def _js_field(self, f: SourceFile, entity: str, owner: str, node, marks: list[Call], used: bool) -> None:
        name, line = node_text(node.child_by_field_name("name")), node.start_point[0] + 1
        by_name = {dotted(m.func).split(".")[-1]: m.args for m in marks}
        validated = [k for k in by_name if k in ("Min", "Max", "Length", "MinLength", "MaxLength", "ArrayMinSize", "ArrayMaxSize", "Matches") or
                     re.match(r"Is[A-Z]", k)]
        items = []
        for mark, op, of in (("Min", ">=", "value"), ("Max", "<=", "value"), ("MinLength", ">=", "length"), ("MaxLength", "<=", "length"),
                             ("ArrayMinSize", ">=", "length"), ("ArrayMaxSize", "<=", "length")):
            if by_name.get(mark) and (v := self.num(by_name[mark][0], f)) is not None:
                items.append((op, v, of))
        for i, x in enumerate(by_name.get("Length", [])[:2]):
            if (v := self.num(x, f)) is not None:
                items.append(((">=", "<=")[i], v, "length"))
        if "IsPositive" in by_name:
            items.append((">", 0, "value"))
        column = next((a for a in by_name.get("Column", []) if isinstance(a, Map)), None)
        if column is not None and (v := number(column.get("length"))) is not None:
            items.append(("<=", v, "length"))
        self._bounds(entity, name, owner, items, f, line, symbol=owner, confidence=Confidence.HIGH, integer="IsInt" in by_name)
        if column is not None and column.get("unique") == Const(True):
            self.unique(entity, [name], f, line, symbol=owner)
        if is_status(name):
            hint = node_text(node.child_by_field_name("type")).lstrip(": ")
            named_enum = column.get("enum") if column is not None else (by_name.get("IsEnum") or [None])[0]
            members = self.enums.get(dotted(named_enum).split(".")[-1] if named_enum is not None else hint) or {}
            values = (self.state_list(named_enum, f) if isinstance(named_enum, Seq) else None) or list(members.values())
            self.status(entity, name, values, self.state(column.get("default"), f) if column is not None else None, f, line,
                        symbol=owner, persisted=column is not None)
        optional = "IsOptional" in by_name or "ValidateIf" in by_name or re.search(rf"\b{re.escape(name)}\s*\?", node_text(node)) or \
            node.child_by_field_name("value") is not None
        if used and validated and not optional:
            self.required(entity, name, owner, f, line, symbol=owner)

    # ------------------------------------------------------------ SQL and Prisma
    def _sql(self) -> None:
        files = [f for f in self.repo.files.values() if self.product(f.path) and (
            (f.language == "sql" and not re.search(r"(?i)[._-](down|undo|rollback)\.sql$", f.path)) or
            (f.language in ("python", "php", "go", "javascript", "typescript", "tsx") and _TABLE.search(f.text)))]
        texts = {f.path: re.sub(r"--[^\n]*", lambda m: " " * len(m[0]), re.split(r"(?im)^--\s*(?:\+goose down|\+migrate down|migrate:down)", f.text)[0])
                 for f in files}
        everything = "\n".join(texts.values())
        # A later migration changed these, and the order of migrations is not known for certain.
        changed = {t.lower() for t in re.findall(
            r"(?i)alter\s+table\s+(?:only\s+)?(?:if\s+exists\s+)?[\"`]?(?:\w+[\"`]?\.[\"`]?)?(\w+)[\"`]?\s+(?:drop|alter|modify|change)\s", everything)}
        changed |= {t.lower() for t in re.findall(r"(?i)drop\s+table\s+(?!if\s+exists)[\"`]?(\w+)", everything)}
        created: dict[str, int] = {}
        for body in texts.values():
            for m in _TABLE.finditer(body):
                created[m[1].lower()] = created.get(m[1].lower(), 0) + 1
        for f in files:
            body = texts[f.path]

            def line(at: int, f=f) -> int:
                return f.text.count("\n", 0, at) + 1

            for m in _TABLE.finditer(body):
                table = m[1].lower()
                if table in changed or created[table] > 1:
                    continue
                entity = self.tables.get(table) or entity_name(table)
                end = _balanced(body, m.end() - 1)
                for part in _split(body[m.end():end]):
                    self._sql_part(entity, part, table, f, line(body.find(part, m.end(), end)), m[1])
            for m in re.finditer(r"(?i)alter\s+table\s+(?:only\s+)?[\"`]?(?:\w+[\"`]?\.[\"`]?)?(\w+)[\"`]?\s+add\s+(constraint\s+[^;]+);", body):
                if m[1].lower() not in changed:
                    self._sql_part(self.tables.get(m[1].lower()) or entity_name(m[1]), m[2], m[1].lower(), f, line(m.start()), m[1])
            for m in re.finditer(r"(?i)create\s+unique\s+index\s+(?:concurrently\s+)?(?:if\s+not\s+exists\s+)?[\"`]?\w*[\"`]?\s+on\s+"
                                 r"[\"`]?(?:\w+[\"`]?\.[\"`]?)?(\w+)[\"`]?\s*(?:using\s+\w+\s*)?\(([^()]*)\)\s*(where\b)?", body):
                columns = [re.sub(r"(?i)[\"`]|\s+(asc|desc).*", "", c).strip() for c in m[2].split(",")]
                if not m[3] and m[1].lower() not in changed and all(re.fullmatch(r"\w+", c) for c in columns):
                    self.unique(self.tables.get(m[1].lower()) or entity_name(m[1]), columns, f, line(m.start()), symbol=m[1])

    def _sql_part(self, entity: str, part: str, table: str, f: SourceFile, line: int, symbol: str) -> None:
        for c in re.finditer(r"(?i)\bcheck\s*\(", part):
            self._check(entity, part[c.end():_balanced(part, c.end() - 1)], table, f, line, symbol)
        if m := re.match(r"(?i)(?:constraint\s+[\"`]?\w+[\"`]?\s+)?unique\s*(?:key|index)?\s*[\"`]?\w*[\"`]?\s*\(([^()]*)\)", part):
            columns = [re.sub(r"[\"`]", "", c).strip() for c in m[1].split(",")]
            if all(re.fullmatch(r"\w+", c) for c in columns):
                self.unique(entity, columns, f, line, symbol=symbol)
        elif (m := re.match(r"[\"`]?(\w+)[\"`]?\s+(\w+)", part)) and m[1].lower() not in (
                "primary", "foreign", "unique", "constraint", "check", "key", "index", "exclude"):
            outside = re.sub(r"'[^']*'|\([^()]*\)", "", part)
            if re.search(r"(?i)\bunique\b", outside):
                self.unique(entity, [m[1]], f, line, symbol=symbol)
            if (size := re.match(r"(?i)[\"`]?\w+[\"`]?\s+(?:var)?char(?:acter)?(?:\s+varying)?\s*\((\d+)\)", part)) and "references" not in part.lower():
                self._bounds(entity, m[1], table, [("<=", float(size[1]), "length")], f, line, symbol=symbol)
            default = re.search(r"(?i)\bdefault\s+'([^']+)'", part)
            if default and is_status(m[1]):
                for s in self.states.get((entity, field_name(m[1])), ()):
                    if s.file is f and default[1] in s.values:
                        s.initial = [default[1]]

    def _prisma(self, f: SourceFile) -> None:
        enums = {}
        for m in re.finditer(r"^enum\s+(\w+)\s*\{([^}]*)\}", f.text, re.M):
            enums[m[1]] = re.findall(r"^\s*(\w+)", re.sub(r"//[^\n]*|@@[^\n]*", "", m[2]), re.M)
        for m in re.finditer(r"^model\s+(\w+)\s*\{", f.text, re.M):
            entity, end = entity_name(m[1]), _balanced(f.text, m.end() - 1)
            for row in re.finditer(r"^[ \t]*(\w+)[ \t]+(\w+)(\[\]|\?)?([^\n]*)", f.text[m.end():end], re.M):
                name, kind, _, rest = row.groups()
                line = f.text.count("\n", 0, m.end() + row.start(1)) + 1
                rest = re.sub(r"//.*", "", rest)
                if re.search(r"@unique\b", rest):
                    self.unique(entity, [name], f, line, symbol=m[1])
                if size := re.search(r"@db\.(?:VarChar|Char)\((\d+)\)", rest):
                    self._bounds(entity, name, m[1], [("<=", float(size[1]), "length")], f, line, symbol=m[1])
                if kind in enums:
                    default = re.search(r"@default\((\w+)\)", rest)
                    self.status(entity, name, enums[kind], default[1] if default else None, f, line, symbol=m[1], persisted=True)
            for group in re.finditer(r"@@unique\(\s*(?:fields:\s*)?\[([^\]]+)\]", f.text[m.end():end]):
                self.unique(entity, re.findall(r"\w+", group[1]), f, f.text.count("\n", 0, m.end() + group.start()) + 1, symbol=m[1])

    # ------------------------------------------------------------ Java, C#, Go, PHP
    def _java(self, f: SourceFile) -> None:
        if not hasattr(self, "_java_bodies"):
            self._java_bodies = {m for g in self.repo.of("java") for m in re.findall(r"@RequestBody\s+(?:@\w+\s+|final\s+)*(\w+)", g.text)}
        for cls in descend(f.tree.root_node, "class_declaration", "record_declaration"):
            name = node_text(cls.child_by_field_name("name"))
            if name not in self._java_bodies and (_ANSWER.search(name) or _CONFIG.search(name)):
                continue
            table = "Entity" in annotations(cls)
            fields = [(d, node_text(v.child_by_field_name("name"))) for d in named(cls.child_by_field_name("body"), "field_declaration")
                      for v in named(d, "variable_declarator")]
            if cls.type == "record_declaration":
                fields += [(p, node_text(p.child_by_field_name("name"))) for p in named(cls.child_by_field_name("parameters"), "formal_parameter")]
            for node, field in fields:
                marks, line = annotations(node), node.start_point[0] + 1
                kind = node_text(node.child_by_field_name("type"))
                items = []

                def value(mark: str, arg: str = "value", marks=marks) -> float | None:
                    raw = marks.get(mark, {}).get(arg)
                    given = (literal(raw) or node_text(raw)).rstrip("LlfFdD") if raw is not None else ""
                    return float(given) if re.fullmatch(r"-?\d+(\.\d+)?", given) else None

                for mark, op in (("Min", ">="), ("Max", "<="), ("DecimalMin", ">="), ("DecimalMax", "<=")):
                    if (v := value(mark)) is not None:
                        inclusive = node_text(marks[mark].get("inclusive")) != "false"
                        items.append((op if inclusive else op[0], v, "value"))
                if "Positive" in marks:
                    items.append((">", 0, "value"))
                if "PositiveOrZero" in marks:
                    items.append((">=", 0, "value"))
                for mark in ("Size", "Length", "Range"):
                    for arg, op in (("min", ">="), ("max", "<=")):
                        if (v := value(mark, arg)) is not None:
                            items.append((op, v, "value" if mark == "Range" else "length"))
                if table and (v := value("Column", "length")) is not None:
                    items.append(("<=", v, "length"))
                whole = re.fullmatch(r"int|long|short|Integer|Long|Short|BigInteger", kind) is not None
                self._bounds(entity_name(name), field, name, items, f, line, symbol=name, integer=whole)
                if table and node_text(marks.get("Column", {}).get("unique")) == "true":
                    self.unique(entity_name(name), [field], f, line, symbol=name)
                if name in self._java_bodies and marks.keys() & {"NotNull", "NotBlank", "NotEmpty"}:
                    self.required(entity_name(name), field, name, f, line, symbol=name)

    def _csharp(self, f: SourceFile) -> None:
        if not hasattr(self, "_csharp_bodies"):
            self._csharp_bodies = {m for g in self.repo.of("csharp") for m in re.findall(r"\[FromBody\]\s*(\w+)", g.text)}
        for cls in descend(f.tree.root_node, "class_declaration", "record_declaration"):
            name = node_text(cls.child_by_field_name("name"))
            if name not in self._csharp_bodies and (_ANSWER.search(name) or _CONFIG.search(name)):
                continue
            for p in named(cls.child_by_field_name("body"), "property_declaration"):
                marks, line = {n: (a, k) for n, a, k in attributes(p)}, p.start_point[0] + 1
                field, kind, items = node_text(p.child_by_field_name("name")), node_text(p.child_by_field_name("type")), []

                def value(node) -> float | None:
                    given = node_text(node).rstrip("mMdDfFlL")
                    return float(given) if re.fullmatch(r"-?\d+(\.\d+)?", given) else None

                if "Range" in marks and len(marks["Range"][0]) >= 2 and not {"MinimumIsExclusive", "MaximumIsExclusive"} & marks["Range"][1].keys():
                    items += [(op, v, "value") for op, x in zip((">=", "<="), marks["Range"][0], strict=False) if (v := value(x)) is not None]
                for mark, op in (("MaxLength", "<="), ("StringLength", "<="), ("MinLength", ">=")):
                    if mark in marks and marks[mark][0] and (v := value(marks[mark][0][0])) is not None:
                        items.append((op, v, "length"))
                if "StringLength" in marks and (v := value(marks["StringLength"][1].get("MinimumLength"))) is not None:
                    items.append((">=", v, "length"))
                self._bounds(entity_name(name), field, name, items, f, line, symbol=name, integer=kind.rstrip("?") in ("int", "long", "short"))
                if name in self._csharp_bodies and "Required" in marks:
                    self.required(entity_name(name), field, name, f, line, symbol=name)

    def _go(self, f: SourceFile) -> None:
        for spec in descend(f.tree.root_node, "type_spec"):
            body, name = spec.child_by_field_name("type"), node_text(spec.child_by_field_name("name"))
            if body is None or body.type != "struct_type" or _ANSWER.search(name) or _CONFIG.search(name):
                continue
            for d in descend(body, "field_declaration"):
                tag, kind = node_text(d.child_by_field_name("tag")), node_text(d.child_by_field_name("type")).lstrip("*")
                m = re.search(r'\b(validate|binding):"([^"]*)"', tag)
                own = named(d, "field_identifier")
                if not m or not own:
                    continue
                shown = re.search(r'\b(?:json|form):"(\w+)', tag)
                field, line = shown[1] if shown else node_text(own[0]), d.start_point[0] + 1
                parts = m[2].split(",dive")[0].split(",")
                numeric = re.fullmatch(r"u?int\d*|float\d+", kind) is not None
                if not numeric and kind != "string" and not kind.startswith("["):
                    continue
                items = []
                for part in parts if not any("|" in p for p in parts) else ():
                    key, _, raw = part.partition("=")
                    op = {"min": ">=", "gte": ">=", "max": "<=", "lte": "<=", "gt": ">", "lt": "<"}.get(key)
                    if op and re.fullmatch(r"-?\d+(\.\d+)?", raw):
                        items.append((op, float(raw), "value" if numeric else "length"))
                self._bounds(entity_name(name), field, name, items, f, line, symbol=name, integer=numeric and "int" in kind)
                if m[1] == "binding" and "required" in parts:  # `validate` runs only where the code calls it
                    self.required(entity_name(name), field, name, f, line, symbol=name)

    def _laravel(self, f: SourceFile) -> None:
        if not re.search(r"extends\s+FormRequest|->validate\(|Validator::make\(", f.text):
            return
        cls = re.search(r"\bclass\s+(\w+)", f.text)
        if not cls:
            return
        is_request = "FormRequest" in f.text
        for block in re.finditer(r"(?:function\s+rules\s*\([^)]*\)[^{]*\{\s*return\s*|->validate\(\s*(?:\$\w+\s*,\s*)?|Validator::make\([^,\[]*,\s*)\[", f.text):
            start = block.end() - 1
            method = re.findall(r"function\s+(\w+)\s*\(", f.text[:start])
            origin = cls[1] if is_request else f"{cls[1]}.{method[-1] if method else ''}"
            entity = entity_name(re.sub(r"^(Store|Update|Create|Edit)|(Request|Controller)$", "", re.sub(r"^(Store|Update|Create|Edit)", "", cls[1])) or cls[1])
            for part in _split(f.text[start + 1:_balanced(f.text, start)]):
                m = re.match(r"['\"](\w+)['\"]\s*=>\s*([\s\S]+)$", part)
                if not m:
                    continue
                given = re.findall(r"'([^']*)'|\"([^\"]*)\"", m[2])
                rules = [r for a, b in given for r in (a or b).split("|")]
                names = {r.split(":")[0] for r in rules}
                of = "value" if names & {"integer", "numeric"} else "length" if names & {"string", "array"} else None
                line, items = f.text.count("\n", 0, f.text.find(part, start)) + 1, []
                for r in rules:
                    key, _, raw = r.partition(":")
                    values = raw.split(",")
                    if of and all(re.fullmatch(r"-?\d+(\.\d+)?", v) for v in values):
                        if key in ("min", "gte") or (key == "between" and len(values) == 2):
                            items.append((">=", float(values[0]), of))
                        if key in ("max", "lte") or (key == "between" and len(values) == 2):
                            items.append(("<=", float(values[-1]), of))
                    if key == "unique" and values[0]:
                        table = values[0].split(".")[-1].lower()
                        self.unique(self.tables.get(table) or entity_name(table), [values[1] if len(values) > 1 and values[1] else m[1]], f, line, symbol=cls[1])
                self._bounds(entity, m[1], origin, items, f, line, symbol=cls[1], integer="integer" in names)
                if "required" in names and not names & {"nullable", "sometimes"}:
                    self.required(entity, m[1], origin, f, line, symbol=cls[1])

    # ------------------------------------------------------------ parameters of a route: quantity: int = Form(ge=1)
    def route_parameters(self) -> None:
        handlers = {r.handler: r for r in self.routes if r.handler}
        for path, tree in self.py_files.items():
            f = self.repo.files[path]
            for n in ast.walk(tree):
                if not isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) or (r := handlers.get(f"{path}::{n.name}")) is None or not r.method:
                    continue
                args = n.args
                positional = [*args.posonlyargs, *args.args]
                defaults = dict(zip([a.arg for a in positional][len(positional) - len(args.defaults):], args.defaults, strict=True))
                defaults |= {a.arg: d for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True) if d is not None}
                for a in [*positional, *args.kwonlyargs]:
                    base, marks, _ = self._annotation(a.annotation)
                    calls = [c for c in map(py_expr, [*marks, *([defaults[a.arg]] if a.arg in defaults else [])]) if isinstance(c, Call)
                             and (dotted(c.func).split(".")[-1] in ("Form", "Body") or (dotted(c.func).split(".")[-1] == "Query" and r.method != "GET"))]
                    items = [x for c in calls for x in self._call_bounds(c, f)]
                    self._bounds(resource(r.path), a.arg, n.name, items, f, a.lineno, symbol=n.name, integer=py_name(base) == "int" if base else False)


# ---------------------------------------------------------------- chains such as z.number().int().min(1)
def chain(e: Expr) -> list[tuple[str, list[Expr]]]:
    out = []
    while True:
        if isinstance(e, Call) and isinstance(e.func, Attr):
            out.append((e.func.name, e.args))
            e = e.func.base
        elif isinstance(e, Attr):
            e = e.base
        else:
            return out[::-1]


def object_fields(e: Expr) -> dict[str, Expr] | None:
    """The fields of z.object({...}) and of what is added with extend, keys or shape."""
    calls = chain(e)
    if not any(n in ("object", "strictObject", "looseObject") for n, _ in calls) or any(n in ("omit", "pick", "partial", "array", "record") for n, _ in calls):
        return None
    out: dict[str, Expr] = {}
    for name, args in calls:
        if name in ("object", "strictObject", "looseObject", "extend", "keys", "shape", "safeExtend", "append") and args and isinstance(args[0], Map):
            out |= {text(k): v for k, v in args[0].pairs if text(k)}
    return out or None
