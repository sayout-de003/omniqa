"""Bitbucket Cloud REST API 2.0. The token is an OAuth or repository access token."""

import re
import secrets
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import quote

from ..core.errors import Conflict, Forbidden, Invalid, NotFound
from .hosts import (
    BRANCH_PREFIX,
    MAX_CHANGED,
    PullRequest,
    RemoteRepository,
    SourceHost,
    check_change,
    check_sha,
)
from .rest import Rest

API = "https://api.bitbucket.org/2.0"
WEB = "https://bitbucket.org"
EVENTS = ["repo:push", "pullrequest:created", "pullrequest:updated", "pullrequest:fulfilled", "pullrequest:rejected"]
_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*")
_STATES = {"running": "INPROGRESS", "passed": "SUCCESSFUL", "failed": "FAILED", "cancelled": "STOPPED", "neutral": "STOPPED"}


def _repo(full_name: str) -> str:
    if not _NAME.fullmatch(full_name):
        raise Invalid("The repository name must look like workspace/repository.")
    return f"/repositories/{full_name}"


class Bitbucket(SourceHost):
    kind, label = "bitbucket", "Bitbucket"
    git_user = "x-token-auth"

    def __init__(self, token: str, *, repository: str | None = None, write: bool = True,
                 on_refused: Callable[[], None] | None = None):
        """`repository` is set for a repository access token, which can see nothing else."""
        self._secret, self.repository, self.can_write = token, repository, write
        self.api = Rest("Bitbucket", "bitbucket", API, {"Authorization": f"Bearer {token}"}, on_refused)

    def _pages(self, path: str, limit: int = 20, **params: Any) -> Iterator[dict[str, Any]]:
        body = self.api.json("GET", path, params={"pagelen": 100, **params})
        for _ in range(limit):
            yield from body["values"]
            if not body.get("next"):
                return
            body = self.api.json("GET", body["next"])

    def list_repositories(self) -> list[RemoteRepository]:
        if self.repository:
            rows = [self.api.json("GET", _repo(self.repository))]
        else:
            spaces = [x["workspace"]["slug"] for x in self._pages("/user/workspaces")]
            rows = [r for s in spaces for r in self._pages(f"/repositories/{quote(s, safe='')}", role="member")]
        return [RemoteRepository(r["full_name"], bool(r.get("is_private")), (r.get("mainbranch") or {}).get("name") or "main")
                for r in rows]

    def clone_url(self, full_name: str) -> str:
        _repo(full_name)
        return f"{WEB}/{full_name}.git"

    def clone_token(self, full_name: str) -> str:
        return self._secret

    def branch_sha(self, full_name: str, branch: str) -> str:
        return self.api.json("GET", f"{_repo(full_name)}/refs/branches/{quote(branch)}")["target"]["hash"]

    def _source(self, full_name: str, path: str, sha: str) -> str:
        return f"{_repo(full_name)}/src/{check_sha(sha)}/{quote(path)}"

    def full_sha(self, full_name: str, sha: str) -> str:
        """Pull request webhooks carry only the first 12 characters."""
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
            raise Invalid("This is not a commit.")
        return sha if len(sha) == 40 else self.api.json("GET", f"{_repo(full_name)}/commit/{sha}")["hash"]

    def get_file(self, full_name: str, path: str, ref: str) -> str:
        sha = ref if re.fullmatch(r"[0-9a-f]{40}", ref) else self.branch_sha(full_name, ref)
        try:
            return self.api.call("GET", self._source(full_name, path, sha), headers={"Accept": "*/*"}).content.decode()
        except UnicodeDecodeError:
            raise Invalid(f"{path} is not a text file.") from None

    def changed_files(self, full_name: str, base: str, head: str, number: int | None = None) -> list[str]:
        # Bitbucket names the commit with the changes first, the opposite of git.
        path = f"/pullrequests/{int(number)}/diffstat" if number else f"/diffstat/{check_sha(head)}..{check_sha(base)}"
        rows = list(self._pages(_repo(full_name) + path, limit=5))
        files = {side["path"] for r in rows for side in (r.get("old"), r.get("new")) if side}
        return sorted(files) if len(rows) < MAX_CHANGED else []

    def _attributes(self, full_name: str, path: str, sha: str) -> list[str] | None:
        """None when the file does not exist."""
        try:
            meta = self.api.json("GET", self._source(full_name, path, sha), params={"format": "meta"})
        except NotFound:
            return None
        return meta.get("attributes") or [] if meta.get("type") == "commit_file" else ["folder"]

    def create_branch_with_patch(self, full_name: str, base_sha: str, branch: str, files: dict[str, str | None],
                                 message: str) -> str:
        self.need_write()
        check_change(branch, files)
        repo = _repo(full_name)
        try:
            tip = self.branch_sha(full_name, branch)
        except NotFound:
            tip = None
        if tip:
            commit = self.api.json("GET", f"{repo}/commit/{tip}")
            changed = {side["path"] for r in self._pages(f"{repo}/diffstat/{tip}") for side in (r.get("old"), r.get("new")) if side}
            return self._same_commit(full_name, tip, [p["hash"] for p in commit["parents"]], base_sha, changed, files, branch)
        fields, uploads = [("message", message), ("branch", branch), ("parents", check_sha(base_sha))], []
        for path, text in files.items():
            attributes = self._attributes(full_name, path, base_sha)
            if set(attributes or []) & {"link", "subrepository", "folder"}:
                raise Invalid(f"{path} is a symbolic link, folder or submodule and cannot be changed.")
            if text is None:
                if attributes is None:
                    raise Conflict(f"{path} does not exist in the base commit.")
                fields.append(("files", "/" + path))
            else:
                uploads.append((path, text, "executable" in (attributes or [])))
        content_type, body = multipart(fields, uploads)
        self.api.call("POST", f"{repo}/src", content=body, headers={"Content-Type": content_type})
        return self.branch_sha(full_name, branch)

    def open_pull_request(self, full_name: str, head: str, base: str, title: str, body: str) -> PullRequest:
        self.need_write()
        if not head.startswith(BRANCH_PREFIX):
            raise Invalid(f"Pull requests are only opened from {BRANCH_PREFIX} branches.")
        path = f"{_repo(full_name)}/pullrequests"
        listed = self._pages(path, limit=1, state="OPEN", pagelen=50, q=f'source.branch.name = "{head}"')
        found = next((x for x in listed if x["destination"]["branch"]["name"] == base and x["source"]["branch"]["name"] == head
                      and ((x["source"].get("repository") or {}).get("full_name") or "").lower() == full_name.lower()), None)
        pr = found or self.api.json("POST", path, json={
            "title": title[:250], "description": body[:32_000], "source": {"branch": {"name": head}},
            "destination": {"branch": {"name": base}}, "close_source_branch": True})
        return PullRequest(pr["id"], pr["links"]["html"]["href"], found is None)

    def set_status(self, full_name, sha, state, *, title, summary, url, branch=None) -> None:
        self.need_write()
        body = {"key": "OMNIQA", "name": "OmniQA", "state": _STATES[state], "description": title[:250], "url": url}
        if not re.fullmatch(r"[0-9a-f]{7,40}", sha):  # a fork's commit may be known by its short form only
            raise Invalid("This is not a commit.")
        self.api.call("POST", f"{_repo(full_name)}/commit/{sha}/statuses/build",
                      json=body | ({"refname": branch} if branch else {}))

    def upsert_comment(self, full_name, number, name, body) -> None:
        self.need_write()
        # Bitbucket shows HTML comments. An unused link definition is not shown.
        marker = f"[//]: # ({name})"
        content = {"content": {"raw": f"{marker}\n\n{body}"[:32_000]}}
        path = f"{_repo(full_name)}/pullrequests/{int(number)}/comments"
        for c in self._pages(path):
            if not c.get("deleted") and ((c.get("content") or {}).get("raw") or "").startswith(marker):
                try:
                    self.api.call("PUT", f"{path}/{c['id']}", json=content)
                    return
                except Forbidden:  # a person pasted the marker
                    continue
        self.api.call("POST", path, json=content)

    def ensure_webhook(self, full_name: str, url: str, secret: str) -> str:
        self.need_write()
        path = f"{_repo(full_name)}/hooks"
        body = {"description": "OmniQA", "url": url, "active": True, "secret": secret, "events": EVENTS}
        known = next((h["uuid"] for h in self._pages(path) if h["url"] == url), None)
        hook = (self.api.json("PUT", f"{path}/{quote(known, safe='')}", json=body) if known
                else self.api.json("POST", path, json=body))
        return hook["uuid"]

    def remove_webhook(self, full_name: str, external_id: str) -> None:
        self.api.call("DELETE", f"{_repo(full_name)}/hooks/{quote(external_id, safe='')}")


def multipart(fields: list[tuple[str, str]], uploads: list[tuple[str, str, bool]]) -> tuple[str, bytes]:
    """Written by hand, because the executable bit travels in a non-standard Content-Disposition parameter."""
    mark = secrets.token_hex(16)
    out = bytearray()
    for name, value in fields:
        out += f'--{mark}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
    for path, text, executable in uploads:
        extra = '; x-attributes="executable"' if executable else ""
        # The leading slash keeps a file called "message" apart from the field of that name.
        head = f'Content-Disposition: form-data; name="/{path}"; filename="{path.rsplit("/", 1)[-1]}"{extra}'
        out += f"--{mark}\r\n{head}\r\nContent-Type: application/octet-stream\r\n\r\n".encode() + text.encode() + b"\r\n"
    out += f"--{mark}--\r\n".encode()
    return f"multipart/form-data; boundary={mark}", bytes(out)


def oauth_client() -> Rest:
    return Rest("Bitbucket", "bitbucket", WEB, {})
