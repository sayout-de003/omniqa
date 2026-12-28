"""Scenarios from a Postman collection (v2.0 and v2.1) or a HAR recording.

Nothing secret is stored: sign-in headers, cookies and keys are dropped, and the worker signs in with the test account
instead. A request that needs a secret in its body is left out. Every request becomes a scenario of its own.
"""

import hashlib
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.scenario import Assertion, ScenarioSpec

from ...core.errors import Invalid
from ..knowledge_graph.capabilities import of_endpoint
from ..knowledge_graph.paths import area, endpoint_key
from .build import UNIQUE, check, no_5xx, request, spec

MAX_REQUESTS = 1000
MAX_BODY = 200_000
METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
_KEPT_HEADERS = {"accept", "accept-language", "content-type", "x-requested-with"}
_SECRET = re.compile(r"passw|passcode|passphrase|secret|token|api[-_]?key|authori[sz]ation|credential|signature|session|cookie|jwt|bearer|csrf|xsrf|"
                     r"^(pwd|pin|otp|auth|key|sig|cvv|cvc)$", re.I)
_CARD = re.compile(r"card[-_ ]?(number|no)$", re.I)
_STATIC = re.compile(r"\.(js|mjs|css|map|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|mp4|webm|mp3)$", re.I)
_DESTROYS = re.compile(r"(^|[/_-])(delete|remove|destroy|purge|wipe|reset|drop)([/_-]|$)", re.I)
_VAR = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_BUILT_IN = {"$timestamp": UNIQUE, "$randomInt": "7", "$randomFirstName": "Omniqa", "$randomLastName": "Test",
             "$randomEmail": f"omniqa-{UNIQUE}@example.com", "$randomExampleEmail": f"omniqa-{UNIQUE}@example.com",
             "$randomUserName": f"omniqa-{UNIQUE}"}


class Skip(Exception):
    pass


@dataclass
class Call:
    name: str
    method: str
    url: str
    query: list[tuple[str, str]] = field(default_factory=list)
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: dict[str, Any] = field(default_factory=dict)  # json_body, form_body or raw_body
    signed_in: bool = False
    statuses: list[int] = field(default_factory=list)
    stated: bool = False  # the author of the collection wrote the expected status down


@dataclass
class Imported:
    specs: list[ScenarioSpec] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    endpoints: set[str] = field(default_factory=set)


def read(document: dict[str, Any], *, form: str, hosts: dict[str, bool], role: str | None, variables: dict[str, str]) -> Imported:
    """`hosts` maps each allowed host to whether it is the application's own, whose addresses are stored without a host."""
    if form == "auto":
        form = "har" if isinstance(document.get("log"), dict) else "postman"
    calls = _har(document) if form == "har" else _postman(document, variables)
    out, seen = Imported(), set()
    for n, (name, call) in enumerate(calls):
        if n >= MAX_REQUESTS:
            out.skipped.append((name, f"Only the first {MAX_REQUESTS} requests are read"))
            break
        try:
            if isinstance(call, Skip):
                raise call
            made = _scenario(call, hosts, role)
        except Skip as e:
            out.skipped.append((name, str(e)))
            continue
        if made.key in seen:
            out.skipped.append((name, "The same request is in the file more than once"))
            continue
        seen.add(made.key)
        out.specs.append(made)
        out.endpoints.add(endpoint_key(call.method, urlsplit(call.url).path))
    return out


def _scenario(c: Call, hosts: dict[str, bool], role: str | None) -> ScenarioSpec:
    if c.method not in METHODS:
        raise Skip(f"The method {c.method[:20]} is not supported")
    try:
        parts = urlsplit(c.url)
        host = parts.netloc.lower()
    except ValueError:
        raise Skip("The address is not valid") from None
    if parts.scheme not in ("http", "https") or not host:
        raise Skip("The address is not a full http address")
    if "@" in host:
        raise Skip("The address holds a username or password")
    own = hosts.get(host.removesuffix(":443" if parts.scheme == "https" else ":80"), hosts.get(host))
    if own is None:
        raise Skip(f"{host[:100]} is not an allowed host of this project")
    path = parts.path or "/"
    if _STATIC.search(path):
        raise Skip("A static file, not an API request")
    if area(path)[0].startswith("auth."):
        raise Skip("Sign-in requests are left out. Add a test account instead")
    signed_in = c.signed_in
    query: dict[str, str] = {}
    for k, v in c.query or parse_qsl(parts.query, keep_blank_values=True):
        if _SECRET.search(k):
            signed_in = True
        else:
            query[k] = v
    if signed_in and not role:
        raise Skip("It needs a signed-in user. Choose a role for the import")
    if _has_secret(c.body.get("json_body")) or _has_secret(c.body.get("form_body")) or _raw_secret(c.body.get("raw_body")):
        raise Skip("The body holds a password, key or card number")
    if len(json.dumps(c.body)) > MAX_BODY:
        raise Skip("The body is larger than 200 KB")
    headers = {k: v for k, v in c.headers if k.lower() in _KEPT_HEADERS and (k.lower() != "content-type" or "raw_body" in c.body)}
    text = json.dumps([path, query, headers, c.body], ensure_ascii=False)
    if "{{" in text.replace(UNIQUE, ""):
        name = next(iter(_VAR.findall(text.replace(UNIQUE, ""))), "")
        raise Skip(f"The variable {name[:80]} has no value" if name else "It holds {{, which has a meaning of its own here")

    writes = c.method not in ("GET", "HEAD", "OPTIONS")
    offer = of_endpoint(c.method, path)
    address = path if own else f"{parts.scheme}://{host}{path}"
    digest = hashlib.sha256(json.dumps([c.method, address, query, c.body], sort_keys=True).encode()).hexdigest()[:10]
    who = role if signed_in else None
    return spec(
        f"import.{c.method} {path[:240]}.{digest}", c.name or f"{c.method} {path}", T.API,
        [request(c.method, address, f"Send {c.method} {path}"[:300], no_5xx(), *_expected(c, writes), query=query, headers=headers,
                 auth_role=who, **c.body)],
        adapter="api", feature_key=offer.key if offer else area(path)[0], user_role=who, mutates_state=writes,
        destructive=c.method == "DELETE" or (writes and bool(_DESTROYS.search(path))), priority=2, risk=S.MEDIUM)


def _expected(c: Call, writes: bool) -> list[Assertion]:
    if c.stated:
        return [check("http_status", "The status is the one that the collection expects", "specified", S.HIGH, one_of=c.statuses)]
    if not c.statuses or c.statuses[0] >= 500:
        return []
    seen = c.statuses[0]
    if seen >= 400:
        return [check("http_status", "The request is refused, as in the recording", severity=S.MEDIUM, op="gte", number=400)]
    if writes:  # sent a second time, a record may exist already
        return [check("http_status", "The request works, as in the recording", severity=S.MEDIUM, one_of=sorted({200, 201, 202, 204, 409, seen}))]
    return [check("http_status", "The request works, as in the recording", severity=S.MEDIUM, op="lt", number=400)]


def _has_secret(v: Any) -> bool:
    if isinstance(v, dict):
        return any((x not in (None, "", False) and bool(_SECRET.search(str(k)) or _CARD.search(str(k)))) or _has_secret(x) for k, x in v.items())
    return isinstance(v, list) and any(_has_secret(x) for x in v)


def _raw_secret(text: str | None) -> bool:
    return bool(text) and bool(_SECRET.search(text) or re.search(r"card[-_ ]?(number|no)\b", text, re.I))


def _parsed(text: str, mime: str) -> dict[str, Any]:
    if "json" in mime or (not mime and text.lstrip()[:1] in ("{", "[")):
        try:
            return {"json_body": json.loads(text)}
        except (ValueError, RecursionError):
            pass
    if "x-www-form-urlencoded" in mime:
        return {"form_body": dict(parse_qsl(text, keep_blank_values=True))}
    if "multipart/" in mime:
        raise Skip("File uploads cannot be imported")
    return {"raw_body": text}


# ---------------------------------------------------------------- HAR
def _har(document: dict[str, Any]) -> Iterator[tuple[str, Call | Skip]]:
    entries = (document.get("log") or {}).get("entries") if isinstance(document.get("log"), dict) else None
    if not isinstance(entries, list):
        raise Invalid("This is not a HAR file: it has no log.entries.")
    for e in entries:
        q = e.get("request") if isinstance(e, dict) else None
        if not isinstance(q, dict) or not isinstance(q.get("url"), str):
            yield "Unreadable entry", Skip("The entry has no request")
            continue
        method = str(q.get("method") or "GET").upper()
        name = f"{method} {urlsplit(q['url'].split('?')[0]).path if '[' not in q['url'][:300] else ''}"[:200]
        try:
            yield name, _recorded(q, e.get("response") or {}, method, name)
        except Skip as why:
            yield name, why
        except (AttributeError, TypeError, ValueError):
            yield name, Skip("The entry could not be read")


def _recorded(q: dict[str, Any], r: dict[str, Any], method: str, name: str) -> Call:
    status = int(r.get("status") or 0)
    if not status:
        raise Skip("The recording has no answer to it")
    mime = str((r.get("content") or {}).get("mimeType") or "").lower()
    if re.match(r"(text/(html|css|javascript)|application/(x-)?javascript|image/|font/|video/|audio/)", mime):
        raise Skip("A page or a static file, not an API request")
    if status == 101 or method == "OPTIONS":
        raise Skip("Not an API request")
    headers = [(str(h["name"]), str(h["value"])) for h in q.get("headers") or [] if not str(h["name"]).startswith(":")]
    body, post = {}, q.get("postData") or {}
    if post.get("text"):
        body = _parsed(str(post["text"]), str(post.get("mimeType") or "").lower())
    elif post.get("params"):
        if "multipart/" in str(post.get("mimeType")):
            raise Skip("File uploads cannot be imported")
        body = {"form_body": {unquote(str(p["name"])): unquote(str(p.get("value", ""))) for p in post["params"]}}
    return Call(name=name, method=method, url=q["url"], headers=headers, body=body, statuses=[200 if status == 304 else status],
                query=[(str(p["name"]), unquote(str(p.get("value", "")))) for p in q.get("queryString") or []] if "?" not in q["url"] else [],
                signed_in=bool(q.get("cookies")) or any(_SECRET.search(k) for k, _ in headers))


# ---------------------------------------------------------------- Postman
_STATUS_TESTS = (
    re.compile(r"to\.have\.status\(\s*(\d{3})\s*\)"), re.compile(r"responseCode\.code\s*===?\s*(\d{3})"),
    re.compile(r"expect\(\s*pm\.response\.code\s*\)\.to\.(?:be\.)?(?:equal|eql|eq)\(\s*(\d{3})\s*\)"),
    re.compile(r"expect\(\s*pm\.response\.code\s*\)\.to\.be\.oneOf\(\s*\[([\d,\s]+)\]\s*\)"))


def _postman(document: dict[str, Any], given: dict[str, str]) -> Iterator[tuple[str, Call | Skip]]:
    if not isinstance(document.get("item"), list):
        raise Invalid("This is not a Postman collection (v2) or a HAR file.")
    own = {str(v.get("key")): str(v.get("value") or "") for v in document.get("variable") or [] if isinstance(v, dict) and not v.get("disabled")}
    values = _BUILT_IN | {k: v for k, v in (own | given).items() if v and not _SECRET.search(k)}

    def fill(text: Any, depth: int = 0) -> str:
        out = _VAR.sub(lambda f: values.get(f[1], f[0]), str(text if text is not None else ""))
        return fill(out, depth + 1) if out != str(text) and depth < 5 else out

    def walk(items: list[Any], folder: str, auth: Any, level: int) -> Iterator[tuple[str, Call | Skip]]:
        for i in items:
            if not isinstance(i, dict):
                continue
            name = f"{folder}{i.get('name') or 'Request'}"[:200]
            if isinstance(i.get("item"), list):
                if level < 20:
                    yield from walk(i["item"], f"{name} / ", i.get("auth") or auth, level + 1)
                continue
            q = i.get("request")
            q = {"url": q, "method": "GET"} if isinstance(q, str) else q
            try:
                if not isinstance(q, dict):
                    raise Skip("The entry has no request")
                yield name, _written(q, i, name, q.get("auth") or auth, fill)
            except Skip as why:
                yield name, why
            except (AttributeError, KeyError, TypeError, ValueError):
                yield name, Skip("The entry could not be read")

    yield from walk(document["item"], "", document.get("auth"), 0)


def _expected_statuses(item: dict[str, Any]) -> list[int]:
    found = set()
    for event in item.get("event") or []:
        lines = (event.get("script") or {}).get("exec") or "" if event.get("listen") == "test" else ""
        code = re.sub(r"(?m)^\s*//.*$", "", "\n".join(lines) if isinstance(lines, list) else str(lines))
        for pattern in _STATUS_TESTS:
            found |= {int(n) for hit in pattern.findall(code) for n in re.findall(r"\d{3}", hit)}
    return sorted(found)


def _pairs(rows: Any, fill) -> list[tuple[str, str]]:
    return [(fill(r["key"]), fill(r.get("value"))) for r in rows or [] if isinstance(r, dict) and r.get("key") and not r.get("disabled")]


def _written(q: dict[str, Any], item: dict[str, Any], name: str, auth: Any, fill) -> Call:
    url = q.get("url") or ""
    query: list[tuple[str, str]] = []
    if isinstance(url, dict):
        query = _pairs(url.get("query"), fill)
        raw = str(url.get("raw") or "")
        if not raw:
            host, path = url.get("host") or "", url.get("path") or ""
            raw = f"{url.get('protocol', 'https')}://{'.'.join(host) if isinstance(host, list) else host}/{'/'.join(map(str, path)) if isinstance(path, list) else path}"
        for v in url.get("variable") or []:
            value = fill(v.get("value"))
            if not value and re.search(rf"/:{re.escape(str(v['key']))}(?=[/?]|$)", raw):
                raise Skip(f"The path variable {str(v['key'])[:80]} has no value")
            raw = re.sub(rf"/:{re.escape(str(v['key']))}(?=[/?]|$)", lambda _, value=value: f"/{value}", raw)
        if url.get("query"):
            raw = raw.split("?")[0]
    else:
        raw = str(url)
    raw = fill(raw).strip()
    if missing := _VAR.findall(raw.replace(UNIQUE, "")):
        raise Skip(f"The variable {missing[0][:80]} has no value")
    if raw and "://" not in raw:
        raw = f"https://{raw}" if re.match(r"[\w-]+(\.[\w-]+)+(:\d+)?(/|$)", raw) else raw
    headers = _pairs(q.get("header"), fill)
    found = _expected_statuses(item)
    return Call(name=name, method=str(q.get("method") or "GET").upper(), url=raw, query=query, headers=headers, body=_body(q.get("body"), headers, fill),
                signed_in=(isinstance(auth, dict) and auth.get("type") not in (None, "noauth")) or any(_SECRET.search(k) for k, _ in headers),
                statuses=found, stated=bool(found))


def _body(b: Any, headers: list[tuple[str, str]], fill) -> dict[str, Any]:
    if not isinstance(b, dict) or b.get("disabled") or not b.get("mode"):
        return {}
    mode, value = b["mode"], b.get(b["mode"])
    if mode == "raw":
        if not value:
            return {}
        language = ((b.get("options") or {}).get("raw") or {}).get("language") or ""
        mime = next((v.lower() for k, v in headers if k.lower() == "content-type"), "") or ("json" if language == "json" else "")
        return _parsed(fill(value), mime)
    if mode == "urlencoded":
        return {"form_body": dict(_pairs(value, fill))}
    if mode == "graphql":
        try:
            given = json.loads(fill((value or {}).get("variables") or "{}"))
        except ValueError:
            raise Skip("The GraphQL variables are not valid JSON") from None
        return {"json_body": {"query": fill((value or {}).get("query")), "variables": given}}
    raise Skip("File uploads and multipart forms cannot be imported")
