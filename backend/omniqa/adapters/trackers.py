"""Issue trackers: Jira Cloud (REST v3) and Linear (GraphQL). Text from the tested application is untrusted: it goes
into Jira as plain text nodes and into Linear inside code blocks."""

import base64
import hashlib
import re
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, NamedTuple

from ..core.errors import AppError, Conflict, Forbidden, Invalid, NotFound
from .rest import Rest

ATLASSIAN = "https://api.atlassian.com"
LINEAR = "https://api.linear.app"
_DECLINED = {"won't do", "won't fix", "wontfix", "duplicate", "cannot reproduce", "declined", "incomplete", "not a bug"}
_SITE = re.compile(r"https://[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net")


class Issue(NamedTuple):
    id: str
    key: str
    url: str
    status: str
    state: str  # open | done | declined


class Section(NamedTuple):
    title: str
    text: str | list[str]


class Tracker(ABC):
    @abstractmethod
    def projects(self) -> list[dict[str, str]]:
        """[{id, name}]: Jira projects or Linear teams."""

    @abstractmethod
    def find(self, ref: str) -> Issue | None:
        """The issue that an earlier create() with this ref made."""

    @abstractmethod
    def create(self, project: str, title: str, sections: list[Section], link: str, ref: str) -> Issue: ...

    @abstractmethod
    def get(self, id_: str) -> Issue: ...

    @abstractmethod
    def move(self, id_: str, *, done: bool) -> Issue: ...


# ---------------------------------------------------------------- Jira
def check_site(url: str) -> str:
    url = url.strip().rstrip("/").lower()
    url = url if url.startswith("https://") else f"https://{url}"
    if not _SITE.fullmatch(url):
        raise Invalid("Use the address of your Jira Cloud site, such as https://acme.atlassian.net.")
    return url


class Jira(Tracker):
    def __init__(self, site: str, api_base: str, email: str, token: str, on_refused: Callable[[], None] | None = None):
        basic = base64.b64encode(f"{email}:{token}".encode()).decode()
        self.site, self.api_base = site, api_base
        self.api = Rest("Jira", "jira", f"{api_base}/rest/api/3", {"Authorization": f"Basic {basic}"}, on_refused)

    @classmethod
    def connect(cls, site: str, email: str, token: str) -> "Jira":
        """A token without scopes works on the site itself; one with scopes only through Atlassian's gateway."""
        direct = cls(site, site, email, token)
        try:
            if direct.projects():
                return direct
        except Forbidden:
            pass
        cloud = Rest("Jira", "jira", site, {}).json("GET", "/_edge/tenant_info")["cloudId"]
        if not re.fullmatch(r"[0-9a-f-]{36}", cloud):
            raise Invalid("This Jira site could not be identified.")
        scoped = cls(site, f"{ATLASSIAN}/ex/jira/{cloud}", email, token)
        if not scoped.projects():
            raise Invalid("This account cannot see any Jira project.", code="no_projects")
        return scoped

    def projects(self) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for _ in range(10):
            body = self.api.json("GET", "/project/search", params={"startAt": len(out), "maxResults": 50, "orderBy": "name"})
            out += [{"id": p["key"], "name": p["name"]} for p in body["values"]]
            if body.get("isLast", True) or not body["values"]:
                break
        return out

    def _issue(self, raw: dict[str, Any]) -> Issue:
        f = raw["fields"]
        category = (f["status"].get("statusCategory") or {}).get("key")
        resolution = ((f.get("resolution") or {}).get("name") or "").replace("’", "'").lower()
        state = "open" if category != "done" else "declined" if resolution in _DECLINED else "done"
        return Issue(str(raw["id"]), raw["key"], f"{self.site}/browse/{raw['key']}", f["status"]["name"], state)

    def find(self, ref: str) -> Issue | None:
        found = self.api.json("GET", "/search/jql", params={"jql": f'labels = "{ref}"', "fields": "status,resolution", "maxResults": 1})
        return self._issue(found["issues"][0]) if found.get("issues") else None

    def _type(self, project: str) -> str:
        body = self.api.json("GET", f"/issue/createmeta/{_key(project)}/issuetypes", params={"maxResults": 200})
        types = {t["name"].lower(): t["id"] for t in body.get("issueTypes", []) if not t.get("subtask")}
        if not types:
            raise Forbidden("The Jira account may not create issues in this project.", code="jira_forbidden")
        return next((types[n] for n in ("bug", "task") if n in types), next(iter(types.values())))

    def create(self, project: str, title: str, sections: list[Section], link: str, ref: str) -> Issue:
        fields = {"project": {"key": _key(project)}, "issuetype": {"id": self._type(project)}, "labels": [ref],
                  "summary": " ".join(title.split())[:250], "description": adf(sections, link)}
        try:
            made = self.api.json("POST", "/issue", json={"fields": fields})
        except Invalid as e:
            if "label" not in e.message.lower():
                raise
            fields.pop("labels")  # not on this project's create screen
            made = self.api.json("POST", "/issue", json={"fields": fields})
        return self.get(made["id"])

    def get(self, id_: str) -> Issue:
        return self._issue(self.api.json("GET", f"/issue/{_key(id_)}", params={"fields": "status,resolution"}))

    def move(self, id_: str, *, done: bool) -> Issue:
        path = f"/issue/{_key(id_)}/transitions"
        options = self.api.json("GET", path, params={"expand": "transitions.fields"})["transitions"]
        free = [t for t in options if not any(f.get("required") and not f.get("hasDefaultValue") for f in (t.get("fields") or {}).values())]
        wanted = ("done",) if done else ("new", "indeterminate")
        chosen = next((t for w in wanted for t in free if t["to"]["statusCategory"]["key"] == w), None)
        if chosen is None:
            raise Conflict("Jira's workflow offers no step that OmniQA can take. Change the issue's status there.", code="no_transition")
        self.api.call("POST", path, json={"transition": {"id": chosen["id"]}})
        return self.get(id_)


def _key(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value):
        raise Invalid("This is not a valid Jira key.")
    return value


def adf(sections: list[Section], link: str) -> dict[str, Any]:
    """Atlassian Document Format. Text nodes are never read as markup."""
    def text(value: str, **kw: Any) -> dict[str, Any]:
        return {"type": "text", "text": value or "-", **kw}

    content: list[dict[str, Any]] = []
    for s in sections:
        content.append({"type": "heading", "attrs": {"level": 3}, "content": [text(s.title)]})
        if isinstance(s.text, list):
            content.append({"type": "orderedList", "content": [
                {"type": "listItem", "content": [{"type": "paragraph", "content": [text(x)]}]} for x in s.text]})
        else:
            content.append({"type": "paragraph", "content": [text(s.text)]})
    content.append({"type": "paragraph", "content": [text("Open in OmniQA", marks=[{"type": "link", "attrs": {"href": link}}])]})
    return {"type": "doc", "version": 1, "content": content}


# ---------------------------------------------------------------- Linear
_ISSUE = "id identifier url state { name type }"


class Linear(Tracker):
    def __init__(self, key: str, on_refused: Callable[[], None] | None = None):
        self._refused = on_refused
        self.api = Rest("Linear", "linear", LINEAR, {"Authorization": key}, on_refused)

    def _ask(self, query: str, **variables: Any) -> dict[str, Any]:
        """GraphQL can answer 200 and still carry errors."""
        try:
            body = self.api.json("POST", "/graphql", json={"query": query, "variables": variables}, retry=query.startswith("query"))
        except Invalid as e:
            raise self._translate(e.message) from None
        if body.get("errors"):
            raise self._translate(str(body["errors"][0].get("message") or "unknown error"))
        return body["data"]

    def _translate(self, message: str) -> AppError:
        message = message.removeprefix("Linear rejected the request: ")
        low = message.lower()
        if "authentic" in low:
            if self._refused:
                self._refused()
            return Forbidden("Linear no longer accepts the key. Connect it again.", code="linear_refused")
        if "not found" in low:
            return NotFound("Linear cannot find this, or the key has no access to it.", code="linear_not_found")
        return Invalid(f"Linear rejected the request: {message[:300]}", code="linear_invalid")

    def projects(self) -> list[dict[str, str]]:
        return [{"id": t["id"], "name": f"{t['name']} ({t['key']})"}
                for t in self._ask("query { teams(first: 200) { nodes { id key name } } }")["teams"]["nodes"]]

    def _issue(self, raw: dict[str, Any]) -> Issue:
        kind = raw["state"]["type"]
        state = "done" if kind == "completed" else "declined" if kind in ("canceled", "duplicate") else "open"
        return Issue(raw["id"], raw["identifier"], raw["url"], raw["state"]["name"], state)

    def find(self, ref: str) -> Issue | None:
        try:
            return self.get(_uuid(ref))
        except NotFound:
            return None

    def create(self, project: str, title: str, sections: list[Section], link: str, ref: str) -> Issue:
        made = self._ask(f"mutation($input: IssueCreateInput!) {{ issueCreate(input: $input) {{ issue {{ {_ISSUE} }} }} }}", input={
            "id": _uuid(ref), "teamId": project, "title": " ".join(title.split())[:250], "description": markdown(sections, link)})
        return self._issue(made["issueCreate"]["issue"])

    def get(self, id_: str) -> Issue:
        return self._issue(self._ask(f"query($id: String!) {{ issue(id: $id) {{ {_ISSUE} }} }}", id=id_)["issue"])

    def move(self, id_: str, *, done: bool) -> Issue:
        states = self._ask("query($id: String!) { issue(id: $id) { team { states { nodes { id type position } } } } }",
                           id=id_)["issue"]["team"]["states"]["nodes"]
        wanted = ("completed",) if done else ("unstarted", "backlog", "started")
        chosen = next((s for w in wanted for s in sorted(states, key=lambda s: s["position"]) if s["type"] == w), None)
        if chosen is None:
            raise Conflict("This Linear team has no fitting status.", code="no_transition")
        made = self._ask(f"mutation($id: String!, $input: IssueUpdateInput!) {{ issueUpdate(id: $id, input: $input) {{ issue {{ {_ISSUE} }} }} }}",
                         id=id_, input={"stateId": chosen["id"]})
        return self._issue(made["issueUpdate"]["issue"])

    def create_webhook(self, url: str, secret: str) -> str:
        """Only a workspace admin's key may do this."""
        made = self._ask("mutation($input: WebhookCreateInput!) { webhookCreate(input: $input) { webhook { id } } }", input={
            "url": url, "secret": secret, "allPublicTeams": True, "resourceTypes": ["Issue"], "label": "OmniQA"})
        return made["webhookCreate"]["webhook"]["id"]

    def delete_webhook(self, id_: str) -> None:
        self._ask("mutation($id: String!) { webhookDelete(id: $id) { success } }", id=id_)


def _uuid(ref: str) -> str:
    """Linear accepts our id for a new issue, so a repeated request cannot make a second one. It must look like UUID v4."""
    return str(uuid.UUID(bytes=hashlib.sha256(ref.encode()).digest()[:16], version=4))


def markdown(sections: list[Section], link: str) -> str:
    out = []
    for s in sections:
        text = "\n".join(f"{n}. {x}" for n, x in enumerate(s.text, 1)) if isinstance(s.text, list) else s.text
        fence = "`" * max([3, *(len(x) + 1 for x in re.findall(r"`+", text))])
        out += [f"### {s.title}", "", fence, text or "-", fence, ""]
    return "\n".join([*out, f"[Open in OmniQA]({link})"])
