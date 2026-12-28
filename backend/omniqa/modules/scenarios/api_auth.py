"""How an application's API signs people in: from its OpenAPI document, else as its own pages were seen to do it."""

import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.protocol import ApiAuth

_USER = re.compile(r"^(user_?name|user|e_?mail|email_?address|login|identifier|user_?id)$", re.I)
_PASSWORD = re.compile(r"^(password|passwd|pwd|pass)$", re.I)
_TOKEN = re.compile(r"^(access_?token|token|jwt|id_?token|auth_?token|bearer)$", re.I)
_SIGN_IN = re.compile(r"log[-_]?in|sign[-_]?in|token|auth|session", re.I)
_OTHER = re.compile(r"regist|sign[-_]?up|reset|forgot|change|refresh|revoke|logout", re.I)


def api_auth(bundle: DiscoveryBundle | None) -> ApiAuth | None:
    if bundle is None:
        return None
    return (_documented(bundle) if bundle.openapi else None) or bundle.api_auth


def _documented(b: DiscoveryBundle) -> ApiAuth | None:
    from .openapi import Doc

    doc = Doc(b.openapi or {})
    schemes = (doc.deref(doc.raw.get("components") or {}).get("securitySchemes") or doc.raw.get("securityDefinitions") or {})
    found = [s for s in map(doc.deref, schemes.values()) if isinstance(s, dict)]
    for s in found:
        flow = (s.get("flows") or {}).get("password") or (s if s.get("flow") == "password" else {})
        if s.get("type") == "oauth2" and flow.get("tokenUrl"):
            return ApiAuth(token_url=_address(str(flow["tokenUrl"]), doc, b), body="form")
    bearer = any((s.get("type") == "http" and str(s.get("scheme", "")).lower() == "bearer")
                 or (s.get("type") == "apiKey" and s.get("in") == "header" and str(s.get("name", "")).lower() == "authorization")
                 for s in found)
    return _operation(doc, b) if bearer or not found else None  # many documents leave the scheme out


def _address(url: str, doc: Any, b: DiscoveryBundle) -> str:
    """A relative token URL is relative to the document. Some documents leave the server's prefix out, so the
    address of an operation in the same document wins."""
    if urlsplit(url).scheme:
        return url
    wanted = "/" + url.lstrip("./")
    for path in doc.raw.get("paths") or {}:
        if path == wanted or doc.prefix + path == wanted:
            return doc.prefix + path
    if url.startswith("/"):
        return url
    ending = next((p for p in doc.raw.get("paths") or {} if p.endswith(wanted)), None)
    return doc.prefix + ending if ending else urljoin(b.openapi_url or b.base_url, url)


def _token_path(doc: Any, schema: Any, depth: int = 0) -> str | None:
    props = (doc.inline(schema) or {}).get("properties") or {}
    for name in props:
        if _TOKEN.match(name):
            return name
    for name, p in props.items():
        if depth < 2 and isinstance(p, dict) and p.get("properties") and (inner := _token_path(doc, p, depth + 1)):
            return f"{name}.{inner}"
    return None


def _operation(doc: Any, b: DiscoveryBundle) -> ApiAuth | None:
    """A POST that takes a user name and a password, nothing else, and returns a token."""
    ranked: list[tuple[int, ApiAuth]] = []
    for path, item in (doc.raw.get("paths") or {}).items():
        op = item.get("post") if isinstance(item, dict) else None
        if not isinstance(op, dict) or "{" in path or _OTHER.search(path):
            continue
        content = doc.deref(op.get("requestBody") or {}).get("content") or {}
        for mime, body in (("application/json", "json"), ("application/x-www-form-urlencoded", "form")):
            schema = doc.inline((content.get(mime) or {}).get("schema") or {})
            props = schema.get("properties") or {}
            user = next((n for n in props if _USER.match(n)), None)
            password = next((n for n in props if _PASSWORD.match(n)), None)
            if not user or not password or set(schema.get("required") or []) - {user, password, "grant_type"}:
                continue
            answers = [doc.deref(r) for code, r in (op.get("responses") or {}).items() if str(code).startswith("2")]
            tokens = [t for r in answers if (t := _token_path(doc, ((r.get("content") or {}).get("application/json") or {}).get("schema") or {}))]
            if tokens or _SIGN_IN.search(path):
                ranked.append((0 if tokens else 1, ApiAuth(
                    token_url=doc.prefix + path, body=body, username_field=user, password_field=password,
                    token_path=tokens[0] if tokens else None)))
    return min(ranked, key=lambda x: x[0])[1] if ranked else None
