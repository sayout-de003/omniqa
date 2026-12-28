"""Data models and form targets from text formats: SQL, Prisma, Mongoose, Sequelize and HTML templates."""

import re

from omniqa_contracts.discovery import ApiCall, ModelInfo, SourceRef, UiElement

from .index import Repo, SourceFile
from .languages import JS
from .python_code import clean_path

_TABLE = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?[\"`\[]?(?:\w+[\"`\]]?\.[\"`\[]?)?(\w+)[\"`\]]?\s*\(", re.I)
_ELEMENT = re.compile(r"<(button|a|input|select|textarea|form|img|label)(?=[\s/>])", re.I)
_ATTRIBUTE = re.compile(r"(?<![\w:-])(id|name|type|aria-label|placeholder|data-testid)\s*=\s*(['\"])([^'\"{}<>]{1,200})\2")
MAX_ELEMENTS = 20_000
_FORM = re.compile(r"<form\b([^>]*)>", re.I)


def _ref(f: SourceFile, start: int, end: int, symbol: str | None = None) -> SourceRef:
    a, b = f.text.count("\n", 0, start) + 1, f.text.count("\n", 0, end) + 1
    return SourceRef(path=f.path, line_start=a, line_end=b, symbol=symbol, excerpt=f.lines(a, b, 2000))


def _balanced(text: str, start: int, limit: int = 20_000) -> int:
    """Index of the bracket that closes the one at `start`."""
    depth, pairs = 0, {"(": 1, "{": 1, "[": 1, ")": -1, "}": -1, "]": -1}
    for i in range(start, min(len(text), start + limit)):
        depth += pairs.get(text[i], 0)
        if depth == 0:
            return i
    return min(len(text), start + limit) - 1


def _split(body: str) -> list[str]:
    parts, depth, last = [], 0, 0
    for i, ch in enumerate(body):
        depth += (ch in "({[") - (ch in ")}]")
        if ch == "," and depth == 0:
            parts.append(body[last:i])
            last = i + 1
    return [p.strip() for p in [*parts, body[last:]] if p.strip()]


def _sql(f: SourceFile) -> list[ModelInfo]:
    out = []
    for m in _TABLE.finditer(f.text):
        end = _balanced(f.text, m.end() - 1)
        fields, relations = [], []
        for part in _split(re.sub(r"--[^\n]*", "", f.text[m.end():end])):
            relations += re.findall(r"(?i)references\s+[\"`]?(\w+)", part)
            c = re.match(r"[\"`\[]?(\w+)[\"`\]]?\s*([\w ]*(?:\([^)]*\))?)", part)
            if not c or c[1].lower() in ("primary", "foreign", "unique", "constraint", "check", "key", "index", "exclude"):
                continue
            info = {"name": c[1], "type": (c[2].split() or [""])[0], "nullable": "not null" not in part.lower()}
            if "unique" in part.lower():
                info["unique"] = True
            if "primary key" in part.lower():
                info["primary_key"] = True
            if fk := re.search(r"(?i)references\s+[\"`]?(\w+)[\"`]?\s*(?:\(\s*[\"`]?(\w+))?", part):
                info["foreign_key"] = ".".join(x for x in fk.groups() if x)
            fields.append(info)
        out.append(ModelInfo(name=m[1], table=m[1], fields=fields, relationships=sorted(set(relations)),
                             ref=_ref(f, m.start(), end, m[1])))
    return out


def _prisma(f: SourceFile) -> list[ModelInfo]:
    out = []
    names = set(re.findall(r"^model\s+(\w+)", f.text, re.M))
    for m in re.finditer(r"^model\s+(\w+)\s*\{", f.text, re.M):
        end = _balanced(f.text, m.end() - 1)
        body = f.text[m.end():end]
        fields, relations = [], []
        for name, kind, mark, rest in re.findall(r"^\s*(\w+)\s+(\w+)(\[\]|\?)?([^\n]*)", body, re.M):
            if kind in names:
                relations.append(kind)
            else:
                fields.append({"name": name, "type": kind, "nullable": mark == "?", "unique": "@unique" in rest,
                               "primary_key": "@id" in rest})
        table = re.search(r'@@map\("([^"]+)"', body)
        out.append(ModelInfo(name=m[1], table=table[1] if table else m[1], fields=fields,
                             relationships=sorted(set(relations)), ref=_ref(f, m.start(), end, m[1])))
    return out


def _js(f: SourceFile) -> list[ModelInfo]:
    out = []
    schemas = {}
    if "mongoose" in f.modules:
        for m in re.finditer(r"(\w+)\s*(?::[^=\n]+)?=\s*new\s+(?:mongoose\.)?Schema(?:<[^>]*>)?\(\s*\{", f.text):
            end = _balanced(f.text, m.end() - 1)
            schemas[m[1]] = (m.start(), end, f.text[m.end():end])
        for m in re.finditer(r"\bmodel(?:<[^>]*>)?\(\s*['\"](\w+)['\"]\s*,\s*(\w+)", f.text):
            if m[2] in schemas:
                start, end, body = schemas[m[2]]
                out.append(_object_model(f, m[1], body, start, end, r"ref\s*:\s*['\"](\w+)"))
    if "sequelize" in f.modules or "sequelize.define" in f.text:
        for m in re.finditer(r"\.define\(\s*['\"](\w+)['\"]\s*,\s*\{", f.text):
            end = _balanced(f.text, m.end() - 1)
            out.append(_object_model(f, m[1], f.text[m.end():end], m.start(), end, r"model\s*:\s*['\"]?(\w+)"))
    return out


def _object_model(f, name, body, start, end, relation: str) -> ModelInfo:
    fields = []
    for part in _split(body):
        if m := re.match(r"['\"]?(\w+)['\"]?\s*:\s*([\s\S]*)", part):
            kind = re.search(r"type\s*:\s*([\w.]+)", m[2]) or re.match(r"[\[{\s]*([\w.]+)", m[2])
            fields.append({"name": m[1], "type": kind[1] if kind else "",
                           "nullable": not re.search(r"required\s*:\s*(\[?\s*true)|allowNull\s*:\s*false", m[2]),
                           "unique": bool(re.search(r"unique\s*:\s*true", m[2]))})
    return ModelInfo(name=name, table=None, fields=fields, relationships=sorted(set(re.findall(relation, body))),
                     ref=_ref(f, start, end, name))


def models(repo: Repo) -> list[ModelInfo]:
    out = []
    for f in repo.files.values():
        if f.language == "prisma":
            out += _prisma(f)
        elif f.language in ("sql", "python", "php", "go") and _TABLE.search(f.text):
            out += _sql(f)
        elif f.language in JS:
            out += _js(f)
    return out


def _tag_end(text: str, start: int, limit: int = 3000) -> int | None:
    """Index of the > that closes a tag. One inside quotes or braces, as in onClick={() => go()}, does not."""
    quote, depth = "", 0
    for i in range(start, min(len(text), start + limit)):
        c = text[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif c in "{}":
            depth += 1 if c == "{" else -1
        elif depth <= 0 and c in "<>":
            return i if c == ">" else None
    return None


def elements(repo: Repo) -> list[UiElement]:
    """Controls in templates and components, found by their text. What a program puts together is left out."""
    out = []
    for f in repo.of("html", "php", "vue", "svelte", "javascript", "tsx"):
        if f.language == "javascript" and not f.path.endswith((".jsx", ".js")):
            continue
        for m in _ELEMENT.finditer(f.text):
            end = _tag_end(f.text, m.end())
            if end is None or len(out) >= MAX_ELEMENTS:
                continue
            attrs = {k: v for k, _, v in _ATTRIBUTE.findall(f.text[m.end():end])}
            text = f.text[end + 1 : end + 201].split("<")[0]
            text = "" if re.search(r"[{}]", text) else " ".join(text.split())
            if attrs or text:
                first = f.text.count("\n", 0, m.start()) + 1
                out.append(UiElement(path=f.path, line_start=first, line_end=first + f.text.count("\n", m.start(), end), tag=m[1].lower(),
                                     text=text, attributes=attrs))
    return out


def form_targets(repo: Repo) -> list[ApiCall]:
    """<form action="/x" method="post"> in server-rendered templates."""
    out = []
    for f in repo.of("html", "php", "vue", "svelte"):
        for m in _FORM.finditer(f.text):
            attrs = {k.lower(): v for k, _, v in re.findall(r"([\w-]+)\s*=\s*(['\"])(.*?)\2", m[1])}
            action = attrs.get("action", "")
            action = re.sub(r"\{\{\s*([^}]*?)\s*\}\}", lambda x: "{" + (re.findall(r"\w+", x[1]) or ["value"])[-1] + "}", action)
            if action.startswith("/") and "{%" not in action:
                out.append(ApiCall(method=attrs.get("method", "get").upper(), path=clean_path(action.split("?")[0]),
                                   ref=_ref(f, m.start(), m.end())))
    return out
