"""What people can do in an area of an application: "Create invoice", "Export reports", "Refund payment".

Named from addresses, forms and buttons. Pure functions; the keys are stable, for example `area.invoice.create`.
"""

import re
from typing import NamedTuple

from omniqa_contracts.discovery import ControlInfo, FormInfo

from .paths import area, normalize, segments, singular

_WORDS = {
    "create": "create new add", "edit": "edit update modify rename change", "delete": "delete remove destroy",
    "search": "search filter", "upload": "upload", "import": "import", "export": "export download",
    "duplicate": "duplicate clone copy",
} | {v: v for v in ("approve reject cancel refund archive restore publish unpublish assign invite share send resend pay checkout ship close "
                    "reopen activate deactivate enable disable block unblock suspend lock unlock verify confirm submit subscribe "
                    "unsubscribe transfer convert merge print schedule complete start stop pause resume retry generate").split()}
VERBS = {w: verb for verb, words in _WORDS.items() for w in words.split()}
# As a button on their own, these say nothing about the area: "Cancel" closes a form.
_NEEDS_OBJECT = {"cancel", "submit", "confirm", "close", "send", "start", "stop", "complete", "share", "print", "copy", "change", "pause",
                 "resume", "retry", "filter", "enable", "disable", "generate", "verify", "add", "new", "create", "update", "schedule"}
_FILLER = {"a", "an", "the", "new", "this", "these", "all", "selected", "your", "my", "another", "as", "for", "item", "it", "now", "changes"}
_PLURAL = {"search", "export", "import"}
_SINGLE = re.compile(r"^(me|my|profile|settings?|account|preferences?|password|company|general|appearance|branding)$", re.I)
_LOGOUT = re.compile(r"\b(log|sign)[ _-]?(out|off)\b", re.I)
_FILE = re.compile(r"\.(csv|xlsx?|pdf|zip|json|docx?|txt)$", re.I)


class Capability(NamedTuple):
    key: str
    name: str
    parent: tuple[str, str] | None  # key and name of the area


def single_object(path: str) -> bool:
    """A page about one thing that always exists, such as a profile. It has no list of records."""
    parts = [s for s in segments(normalize(path)) if s.lower() not in ("edit", "update")]
    return bool(parts) and "{}" not in parts and bool(_SINGLE.match(parts[-1]))


def _capability(path: str, verb: str, noun: str = "", name: str = "") -> Capability | None:
    key, title = area(path)
    if key.startswith("auth."):
        return None
    slug = f"{verb}-{noun}" if noun else verb
    label = verb.replace("-", " ").capitalize()
    if not name:
        words = title.lower().split()
        one = " ".join([*words[:-1], singular(words[-1])])
        if key == "home":
            name = f"{label} {noun.replace('-', ' ')}".strip()
        elif noun:
            name = f"{label} {noun.replace('-', ' ')} on {one}"
        else:
            name = f"{label} {title.lower() if verb in _PLURAL or single_object(path) else one}" + (" file" if verb == "upload" else "")
    return Capability(f"{key}.{slug}"[:300], name[:200], (key, title))


def _noun(words: list[str], path: str) -> str:
    """What a button acts on, when that is not the area's own record."""
    words = [singular(w) for w in words if w not in _FILLER]
    own = {singular(w) for w in re.split(r"[\s/_-]+", area(path)[1].lower())}
    return "" if not words or set(words) & own else "-".join(words[:3])


def of_endpoint(method: str, path: str) -> Capability | None:
    parts = [s.lower() for s in segments(normalize(path)) if s != "api" and not re.fullmatch(r"v\d+", s)]
    key = area(path)[0]
    if key.startswith("auth.") or not parts:
        return None
    rest = parts if key == "home" else parts[key.removeprefix("area.").count("/") + 1 :]
    method, last = method.upper(), next((i for i in range(len(rest) - 1, -1, -1) if rest[i] != "{}"), None)
    if last is not None:
        word = rest[last]
        verb = VERBS.get(word) or VERBS.get(re.split(r"[_-]", word)[0])
        if verb and not (method == "GET" and verb not in ("create", "edit", "delete", "search", "export", "print")):
            return _capability(path, verb)
        if method == "GET" or last == 0:
            return None
        if singular(word) == word and last == len(rest) - 1:
            return _capability(path, re.sub(r"[^a-z0-9]+", "-", word))  # POST /invoices/{id}/void
        nested = {"POST": "create", "PUT": "edit", "PATCH": "edit", "DELETE": "delete"}.get(method)
        return _capability(path, nested, singular(word)) if nested else None
    if method == "GET" or parts[0] in VERBS:
        return None
    if method == "POST" and not rest and not single_object(path):
        return _capability(path, "create")
    return _capability(path, "delete" if method == "DELETE" else "edit") if method in ("POST", "PUT", "PATCH", "DELETE") else None


def of_graphql(kind: str, name: str) -> Capability | None:
    """A mutation is something people can do; a query only reads."""
    words = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name)
    if kind != "mutation" or not words:
        return None
    text = " ".join(words).lower()
    return Capability(f"area.graphql.{text.replace(' ', '-')}"[:300], text.capitalize()[:200], ("area.graphql", "GraphQL"))


def of_label(text: str, path: str) -> Capability | None:
    """From the words on a button."""
    if _LOGOUT.search(text):
        return Capability("auth.logout", "Sign out", None)
    words = re.findall(r"[a-z]+", text.lower())
    if not words or len(words) > 6 or words[0] not in VERBS:
        return None
    first, verb = words[0], VERBS[words[0]]
    if first == "add" and "to" in words[1:-1]:
        place = "-".join(words[words.index("to") + 1 :][:2])
        return _capability(path, "add-to-" + place, name=f"Add to {place.replace('-', ' ')}")
    real = [w for w in words[1:] if w not in _FILLER]
    if first in _NEEDS_OBJECT and not real:
        return None
    return _capability(path, verb, _noun(real, path) if verb == "create" else "")


def of_control(c: ControlInfo, page_route: str) -> Capability | None:
    if c.kind == "link" and c.href and not c.href.startswith(("mailto:", "tel:", "javascript:")):
        if _LOGOUT.search(f"{c.name} {c.href}"):
            return Capability("auth.logout", "Sign out", None)
        if "download" in c.attributes or _FILE.search(c.href.split("?")[0]):
            return of_label(c.name, page_route)
        same = area(c.href)[0] == area(page_route)[0]
        return of_endpoint("GET", c.href) or (of_label(c.name, page_route) if same else None)
    return of_label(c.name, page_route) if c.kind in ("button", "menu", "link") else None


def of_form(form: FormInfo, page_route: str) -> Capability | None:
    fixed = {"login": "/login", "register": "/register", "reset": "/reset"}.get(form.purpose)
    if fixed:
        return Capability(*area(fixed), None)
    if form.purpose in ("search", "upload", "delete"):
        return _capability(page_route, form.purpose)
    named = of_label(form.submit.name, page_route) if form.submit else None
    if form.purpose == "other":
        return named
    if form.purpose == "edit" or single_object(page_route):
        return _capability(page_route, "edit")
    if named and "." in named.key and named.key.rsplit(".", 1)[1] != "create" and not named.key.startswith("auth."):
        return named
    sent_to = of_endpoint("POST", form.action) if form.method == "post" and form.action else None
    return sent_to if sent_to and sent_to.parent == area(page_route) else _capability(page_route, "create")
