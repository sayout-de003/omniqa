"""OmniQA's own static rules for Python, JavaScript and TypeScript. They read the syntax tree and never run code.

They add to the ones in repo/python_code.py and repo/js_code.py. A rule follows a value from the request to a dangerous
call inside one function only, so it misses some cases and reports some that are safe: a match is a question, not proof.
No rule or pattern was taken from another product's rule set.
"""

import ast
import re
import warnings
from collections.abc import Callable, Iterator
from dataclasses import dataclass

from omniqa_contracts.discovery import StaticIssue
from omniqa_contracts.enums import Confidence as C
from omniqa_contracts.enums import Severity as S

from ..repo.index import Repo, SourceFile, callee_name, node_text
from ..repo.languages import JS, parse


@dataclass(frozen=True)
class Rule:
    title: str
    severity: S
    confidence: C
    detail: str
    fix: str
    cwe: int


RULES: dict[str, Rule] = {
    "user-path": Rule("A file path comes from the request", S.HIGH, C.MEDIUM,
                      "A value such as ../../etc/passwd could reach files outside the intended folder.",
                      "Resolve the path and check that it is still inside the intended folder.", 22),
    "user-url": Rule("The server opens an address from the request", S.HIGH, C.MEDIUM,
                     "A visitor could make the server call internal systems.",
                     "Allow only known hosts, and reject private addresses after resolving the name.", 918),
    "open-redirect": Rule("A redirect target comes from the request", S.MEDIUM, C.MEDIUM,
                          "A link to your site could send visitors to another site.",
                          "Accept only paths on your own site, or a fixed list of targets.", 601),
    "template-injection": Rule("A template is built from input", S.HIGH, C.MEDIUM,
                               "Template code in the input would run on the server.",
                               "Keep the template fixed and pass the input as a variable.", 1336),
    "insecure-token": Rule("A secret value comes from a predictable random generator", S.HIGH, C.MEDIUM,
                           "Its output can be predicted, so a token or code could be guessed.",
                           "Use the secrets module in Python, or crypto.randomUUID and crypto.randomBytes in JavaScript.", 338),
    "weak-cipher": Rule("Outdated encryption", S.MEDIUM, C.HIGH, "DES, RC4 and ECB mode do not protect data well.",
                        "Use AES-GCM or ChaCha20-Poly1305.", 327),
    "jwt-none": Rule("JWTs without a signature are accepted", S.CRITICAL, C.HIGH,
                     "Anyone could write a token that this code accepts.", "Remove 'none' from the allowed algorithms.", 347),
    "cookie-flags": Rule("A session cookie can be read by scripts", S.MEDIUM, C.MEDIUM,
                         "Without HttpOnly, a script injected into a page can steal the session.",
                         "Set HttpOnly, Secure and SameSite.", 1004),
    "csrf-disabled": Rule("Cross-site request protection is switched off", S.MEDIUM, C.LOW,
                          "Another site could send this request for a signed-in visitor.",
                          "Remove csrf_exempt, or check a signature or token in the view.", 352),
    "archive-extraction": Rule("An archive is unpacked without checking its paths", S.MEDIUM, C.MEDIUM,
                               "A crafted archive could write files outside the target folder.",
                               "Pass filter='data' to extractall, or check every member's path.", 22),
    "xml-entities": Rule("The XML parser loads external entities", S.HIGH, C.HIGH,
                         "Crafted XML could read files or call internal systems.",
                         "Turn off resolve_entities, or use defusedxml.", 611),
    "insecure-temp-file": Rule("A temporary file name can be guessed", S.LOW, C.HIGH,
                               "Another process could create the file first.", "Use tempfile.NamedTemporaryFile or mkstemp.", 377),
    "mass-assignment": Rule("A whole request body is stored", S.MEDIUM, C.MEDIUM,
                            "A visitor could set fields that they should not control, such as a role.",
                            "Copy only the fields that the visitor may set.", 915),
    "operator-injection": Rule("A database filter uses the raw request", S.MEDIUM, C.LOW,
                               "With MongoDB, an object in place of text can change what the filter matches.",
                               "Convert the value to text, or validate the body first.", 943),
    "token-in-local-storage": Rule("A session token is kept in local storage", S.LOW, C.MEDIUM,
                                   "Any script on the page can read it.", "Keep it in an HttpOnly cookie.", 922),
    "dynamic-function": Rule("Code is created from text", S.HIGH, C.MEDIUM, "Input that reaches it would run as code.",
                             "Replace it with ordinary code or a fixed table of functions.", 95),
}
_SECRET_NAME = re.compile(r"(?i)(^|_|[a-z])(token|secret|password|passwd|otp|nonce|session_?id|api_?key|reset_?code|csrf|salt)")
_COOKIE = re.compile(r"(?i)^['\"]?[\w.-]*(sess|sid['\"]?$|auth|token|jwt)")
_TEST = re.compile(r"(^|/)(tests?|__tests__|spec|fixtures?|examples?|migrations)/|(^|/)(test_|conftest)|[._](test|spec)\.")
Hit = tuple[str, int, int]  # rule, first line, last line


def run(repo: Repo, check: Callable[[], None]) -> list[StaticIssue]:
    out = []
    for f in repo.files.values():
        if _TEST.search(f.path) or f.language not in (*JS, "python"):
            continue
        check()
        hits = set(_python(f, repo) if f.language == "python" else _js(f))
        for rule, start, end in sorted(hits, key=lambda h: (h[1], h[0])):
            r = RULES[rule]
            out.append(StaticIssue(
                rule=rule, title=r.title, severity=r.severity, confidence=r.confidence, detail=r.detail,
                ref={"path": f.path, "line_start": start, "line_end": end, "excerpt": f.lines(start, min(end, start + 7), 600)}))
    return out


# ---------------------------------------------------------------- Python
_PY_REQUEST = re.compile(r"\b(?:self\.)?request\.(?:args|form|values|json|get_json|data|files|cookies|headers|GET|POST|FILES|"
                         r"COOKIES|META|query_params|path_params|body|view_args)\b")
_PY_SAFE = re.compile(r"\b(?:int|float|bool|UUID|quote|quote_plus|secure_filename|basename|url_for|reverse|len|hash|sha256)\($")
_PATH_CHECK = re.compile(r"is_relative_to|commonpath|safe_join|secure_filename|\.relative_to\(")
_URL_CHECK = re.compile(r"(?i)allowed|allow_?list|whitelist|url_has_allowed_host|is_safe_url|urlparse|urlsplit|is_private|is_global")
_FETCHERS = re.compile(r"^(?:requests|httpx)\.(?:get|post|put|patch|delete|head|request|stream)$|(?:^|\.)urlopen$|^urllib\.request\.")


def _dotted(n: ast.AST | None) -> str:
    parts = []
    while isinstance(n, ast.Attribute):
        parts.append(n.attr)
        n = n.value
    return ".".join([n.id, *reversed(parts)]) if isinstance(n, ast.Name) else ".".join(reversed(parts))


def _functions(tree: ast.Module) -> Iterator[ast.AST]:
    yield tree
    yield from (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef))


def _own(scope: ast.AST) -> Iterator[ast.AST]:
    """In source order, without nested functions."""
    for n in ast.iter_child_nodes(scope):
        yield n
        if not isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef):
            yield from _own(n)


def _route_inputs(fn: ast.AST) -> set[str]:
    """FastAPI and Flask hand request values over as parameters of the route function."""
    if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
        return set()
    if not any(isinstance(d, ast.Call) and _dotted(d.func).split(".")[-1] in
               ("get", "post", "put", "patch", "delete", "route", "api_route") for d in fn.decorator_list):
        return set()
    out = set()
    for a in [*fn.args.args, *fn.args.kwonlyargs]:
        kind = ast.unparse(a.annotation) if a.annotation else "str"
        if re.search(r"\bstr\b", kind) and "Depends" not in kind and "Literal" not in kind:
            out.add(a.arg)
    return out


def _tainted(n: ast.AST | None, names: set[str]) -> bool:
    if n is None:
        return False
    if isinstance(n, ast.Call) and _PY_SAFE.search(_dotted(n.func).split(".")[-1] + "("):
        return False
    if isinstance(n, ast.Name):
        return n.id in names
    if isinstance(n, ast.Attribute) and _PY_REQUEST.match(ast.unparse(n)):
        return True
    return any(_tainted(c, names) for c in ast.iter_child_nodes(n))


def _python(f: SourceFile, repo: Repo) -> Iterator[Hit]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(f.text)
    except (SyntaxError, ValueError, RecursionError):
        repo.note(f"{f.path} could not be parsed, so the rules did not run on it.")
        return
    for scope in _functions(tree):
        names = _route_inputs(scope)
        text = ast.unparse(scope) if scope is not tree else ""
        if any(_dotted(d) .split(".")[-1] == "csrf_exempt" for d in getattr(scope, "decorator_list", [])):
            yield "csrf-disabled", scope.lineno, scope.lineno
        for n in _own(scope):
            if isinstance(n, ast.Assign | ast.AnnAssign | ast.NamedExpr):
                targets = n.targets if isinstance(n, ast.Assign) else [n.target]
                plain = [t for t in targets if isinstance(t, ast.Name)]
                for t in plain:
                    (names.add if _tainted(n.value, names) else names.discard)(t.id)
                if n.value and any(_SECRET_NAME.search(_dotted(t)) for t in targets) and _py_random(n.value):
                    yield "insecure-token", n.lineno, n.end_lineno
            elif isinstance(n, ast.Return) and _SECRET_NAME.search(getattr(scope, "name", "")) and n.value and _py_random(n.value):
                yield "insecure-token", n.lineno, n.end_lineno
            elif isinstance(n, ast.Call):
                yield from ((rule, n.lineno, n.end_lineno) for rule in _py_call(n, names, text))


def _py_random(n: ast.AST) -> bool:
    return any(isinstance(c, ast.Call) and re.fullmatch(
        r"random\.(random|randint|randrange|choice|choices|sample|getrandbits|uniform)", _dotted(c.func)) for c in ast.walk(n))


def _py_call(c: ast.Call, names: set[str], text: str) -> Iterator[str]:
    name = _dotted(c.func)
    last = name.split(".")[-1]
    kw = {k.arg: k.value for k in c.keywords if k.arg}
    first = c.args[0] if c.args else kw.get("path") or kw.get("url") or kw.get("location")
    dirty = _tainted(first, names)
    if dirty and last in ("open", "send_file", "FileResponse", "read_text", "remove", "unlink", "rmtree", "Path") and \
            name not in ("urllib.request.urlopen", "webbrowser.open") and not _PATH_CHECK.search(text):
        yield "user-path"
    url = kw.get("url") or (c.args[1] if last in ("request", "stream") and len(c.args) > 1 else first)
    if _FETCHERS.search(name) and _tainted(url, names) and not _fixed_host(url) and not _URL_CHECK.search(text):
        yield "user-url"
    if dirty and last in ("redirect", "RedirectResponse", "HttpResponseRedirect") and not _fixed_host(first) and \
            not _URL_CHECK.search(text):
        yield "open-redirect"
    if last in ("render_template_string", "from_string", "Template") and dirty:
        yield "template-injection"
    if re.search(r"(^|\.)(DES3?|ARC4|Blowfish)\.new$|algorithms\.(TripleDES|ARC4|Blowfish)$|modes\.ECB$", name) or \
            any(_dotted(a).endswith("MODE_ECB") for a in [*c.args, *kw.values()]):
        yield "weak-cipher"
    if name.endswith("jwt.decode") and any(isinstance(x, ast.Constant) and str(x.value).lower() == "none"
                                           for x in ast.walk(kw.get("algorithms") or ast.Pass())):
        yield "jwt-none"
    if last == "set_cookie" and (key := c.args[0] if c.args else kw.get("key")) and isinstance(key, ast.Constant) and \
            _COOKIE.search(str(key.value)) and not (isinstance(h := kw.get("httponly"), ast.AST) and
                                                    not (isinstance(h, ast.Constant) and not h.value)):
        yield "cookie-flags"
    if last == "extractall" and "filter" not in kw and "tar" in (text or name).lower():
        yield "archive-extraction"
    if last == "XMLParser" and isinstance(v := kw.get("resolve_entities"), ast.Constant) and v.value is True:
        yield "xml-entities"
    if name == "tempfile.mktemp":
        yield "insecure-temp-file"


def _fixed_host(n: ast.AST | None) -> bool:
    """f"https://api.example.com/{x}" and "/items/" + x cannot leave the host that the code names."""
    while isinstance(n, ast.BinOp):
        n = n.left
    if isinstance(n, ast.JoinedStr) and n.values:
        n = n.values[0]
    return isinstance(n, ast.Constant) and isinstance(n.value, str) and \
        bool(re.match(r"https?://[^/]+/|/(?![/\\])[^/\\]", n.value))


# ---------------------------------------------------------------- JavaScript and TypeScript
_JS_REQUEST = re.compile(r"\b(?:req|request|ctx\.request|ctx|c\.req)\.(?:query|params|body|headers|cookies|param|files?)\b"
                         r"|\b(?:searchParams|URLSearchParams\([^)]*\))\.get\(")
_JS_SAFE = re.compile(r"^(?:parseInt|Number|Boolean|String|encodeURIComponent|path\.basename|basename|\w*\.?(?:safeParse|parse|validate\w*))$")
_JS_PATH_CHECK = re.compile(r"startsWith\(|path\.relative\(|basename\(")
_JS_URL_CHECK = re.compile(r"(?i)allowed|allowlist|whitelist|new URL\(|startsWith\(|isPrivate")
_FUNCTIONS = {"function_declaration", "function_expression", "arrow_function", "method_definition", "generator_function_declaration"}
_READERS = {"readFile", "readFileSync", "createReadStream", "sendFile", "download", "unlink", "unlinkSync", "writeFile",
            "writeFileSync", "createWriteStream"}
_STORES = {"create", "insertOne", "insertMany", "findByIdAndUpdate", "findOneAndUpdate", "updateOne", "build", "update"}


def _js_tainted(n, names: set[str]) -> bool:
    if n is None or n.type in ("string", "number", "property_identifier"):
        return False
    if n.type == "call_expression" and _JS_SAFE.match(callee_name(n.child_by_field_name("function")) or ""):
        return False
    if n.type == "identifier":
        return node_text(n) in names
    if n.type == "member_expression" and _JS_REQUEST.match(node_text(n)):
        return True
    if n.type == "call_expression" and _JS_REQUEST.search(node_text(n)[:200]):
        return True
    return any(_js_tainted(c, names) for c in n.named_children)


def _js(f: SourceFile) -> Iterator[Hit]:
    tree = parse(f.language, f.data)
    # (node, names from the request, text of the function around it)
    stack: list[tuple[object, set[str], str]] = [(tree.root_node, set(), "")]
    while stack:
        n, names, text = stack.pop()
        if n.type in _FUNCTIONS:
            names, text = set(names), node_text(n)[:20_000]
        for rule in _js_node(n, names, text, f):
            yield rule, n.start_point[0] + 1, n.end_point[0] + 1
        # Reversed, so that a declaration is seen before the statements that use it.
        stack.extend((c, names, text) for c in reversed(n.named_children))


def _js_node(n, names: set[str], text: str, f: SourceFile) -> Iterator[str]:
    if n.type in ("variable_declarator", "assignment_expression"):
        left = n.child_by_field_name("name") or n.child_by_field_name("left")
        value = n.child_by_field_name("value") or n.child_by_field_name("right")
        if left is None or value is None:
            return
        if left.type == "identifier":
            (names.add if _js_tainted(value, names) else names.discard)(node_text(left))
        elif left.type == "object_pattern" and _js_tainted(value, names):
            names.update(re.findall(r"[\w$]+(?=\s*(?:[,}=]|$))", node_text(left)))
        if value.type not in _FUNCTIONS and "Math.random" in node_text(value)[:500] and _SECRET_NAME.search(node_text(left)):
            yield "insecure-token"
    elif n.type == "return_statement" and "Math.random" in node_text(n)[:500]:
        if m := re.match(r"(?:async\s+)?function\s+(\w+)", text):
            if _SECRET_NAME.search(m[1]):
                yield "insecure-token"
    elif n.type == "new_expression":
        if node_text(n.child_by_field_name("constructor")) == "Function":
            yield "dynamic-function"
    elif n.type == "call_expression":
        yield from _js_call(n, names, text, f)


def _js_call(n, names: set[str], text: str, f: SourceFile) -> Iterator[str]:
    name = callee_name(n.child_by_field_name("function")) or ""
    last, list_ = name.split(".")[-1], n.child_by_field_name("arguments")
    args = list_.named_children if list_ is not None else []
    if not args:
        return
    first, raw = args[0], node_text(args[0])
    dirty = _js_tainted(first, names)
    modules = " ".join(f.modules) if f.modules else f.text[:5000]
    if last in _READERS and dirty and not _JS_PATH_CHECK.search(text):
        yield "user-path"
    if (name in ("fetch", "axios", "got") or re.match(r"(axios|got|https?)\.(get|post|put|patch|delete|request)$", name)) and \
            dirty and not re.match(r"[`'\"](https?://[^/$`]+/|/(?!/))", raw) and not _JS_URL_CHECK.search(text) and \
            _server_side(text, modules):
        yield "user-url"
    if last == "redirect" and any(_js_tainted(a, names) for a in args) and not re.match(r"[`'\"](https?://[^/$`]+/|/[^/])", node_text(args[-1])) \
            and not _JS_URL_CHECK.search(text):
        yield "open-redirect"
    if last in ("createCipher", "createDecipher") or last in ("createCipheriv", "createDecipheriv") and \
            re.match(r"(?i)['\"](des|rc4|bf|.*-ecb)", raw):
        yield "weak-cipher"
    if name.endswith(("jwt.verify", "jsonwebtoken.verify")) and re.search(r"(?i)algorithms\s*:\s*\[[^\]]*['\"]none['\"]", node_text(n)):
        yield "jwt-none"
    if last == "cookie" and len(args) >= 2 and _COOKIE.search(raw) and \
            not re.search(r"httpOnly\s*:\s*(true|[a-zA-Z_])", node_text(args[2]) if len(args) > 2 and args[2].type == "object" else
                          "httpOnly: x" if len(args) > 2 else ""):
        yield "cookie-flags"
    if last in _STORES and "." in name and any(re.fullmatch(r"(?:req|request|ctx\.request)\.body", node_text(a)) for a in args):
        yield "mass-assignment"
    if re.search(r"mongoose|mongodb", modules) and last in ("find", "findOne", "deleteOne", "deleteMany", "updateOne") and \
            first.type == "object" and re.search(r":\s*(?:req|request|ctx\.request)\.(?:body|query)\.\w+\s*[,}]", raw):
        yield "operator-injection"
    if name in ("localStorage.setItem", "window.localStorage.setItem") and re.search(r"(?i)token|jwt|session", raw):
        yield "token-in-local-storage"
    if name in ("setTimeout", "setInterval") and first.type in ("template_string", "binary_expression"):
        yield "dynamic-function"


def _server_side(text: str, modules: str) -> bool:
    """In a browser, opening an address from the page's own URL is normal."""
    return bool(re.search(r"\b(req|request|ctx)\b", text) or re.search(r"\b(express|fastify|koa|next/server)\b", modules))
