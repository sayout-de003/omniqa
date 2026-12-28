"""GitLab REST API v4, for gitlab.com and self-managed servers. The token is an OAuth or project access token."""

import base64
import hashlib
import hmac
import time
from collections.abc import Callable, Iterator, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

from ..core.errors import Conflict, Invalid, NotFound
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

CLOUD = "https://gitlab.com"
SCOPES = {"write": "api", "read": "read_api read_repository"}  # GitLab has nothing narrower that can open merge requests
_STATES = {"running": "running", "passed": "success", "failed": "failed", "cancelled": "canceled", "neutral": "skipped"}


def _project(full_name: str) -> str:
    parts = full_name.split("/")
    if len(parts) < 2 or any(p in ("", ".", "..") for p in parts):
        raise Invalid("The repository name must look like group/project.")
    return f"/projects/{quote(full_name, safe='')}"


class GitLab(SourceHost):
    kind, label = "gitlab", "GitLab"
    git_user = "oauth2"

    def __init__(self, base_url: str, token: str, *, write: bool = True, on_refused: Callable[[], None] | None = None):
        self.base_url, self._secret, self.can_write = base_url, token, write
        self.api = Rest("GitLab", "gitlab", f"{base_url}/api/v4", {"Authorization": f"Bearer {token}"}, on_refused)

    def _pages(self, path: str, limit: int = 20, **params: Any) -> Iterator[dict[str, Any]]:
        page = "1"
        for _ in range(limit):
            r = self.api.call("GET", path, params={"per_page": 100, **params, "page": page})
            yield from r.json()
            page = r.headers.get("x-next-page", "")
            if not page.isdigit():
                return

    def list_repositories(self) -> list[RemoteRepository]:
        return [RemoteRepository(p["path_with_namespace"], p.get("visibility") != "public", p.get("default_branch") or "main")
                for p in self._pages("/projects", membership="true", archived="false", order_by="id")]

    def clone_url(self, full_name: str) -> str:
        _project(full_name)
        return f"{self.base_url}/{full_name}.git"

    def clone_token(self, full_name: str) -> str:
        return self._secret

    def branch_sha(self, full_name: str, branch: str) -> str:
        return self.api.json("GET", f"{_project(full_name)}/repository/branches/{quote(branch, safe='')}")["commit"]["id"]

    def get_file(self, full_name: str, path: str, ref: str) -> str:
        body = self.api.json("GET", f"{_project(full_name)}/repository/files/{quote(path, safe='')}", params={"ref": ref})
        try:
            return base64.b64decode(body["content"]).decode()
        except UnicodeDecodeError:
            raise Invalid(f"{path} is not a text file.") from None

    def changed_files(self, full_name: str, base: str, head: str, number: int | None = None) -> list[str]:
        if number:
            diffs = list(self._pages(f"{_project(full_name)}/merge_requests/{int(number)}/diffs", limit=5))
        else:
            body = self.api.json("GET", f"{_project(full_name)}/repository/compare",
                                 params={"from": base, "to": head, "straight": "true"})
            diffs = [] if body.get("compare_timeout") else body["diffs"]
        files = {d[k] for d in diffs for k in ("old_path", "new_path")}
        return sorted(files) if len(diffs) < MAX_CHANGED else []

    def _modes(self, full_name: str, ref: str, paths: set[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for folder in sorted({p.rpartition("/")[0] for p in paths}):
            try:
                for e in self._pages(f"{_project(full_name)}/repository/tree", path=folder, ref=ref):
                    if e["path"] in paths:
                        found[e["path"]] = e["mode"]
            except NotFound:  # a new folder
                continue
        return found

    def create_branch_with_patch(self, full_name: str, base_sha: str, branch: str, files: dict[str, str | None],
                                 message: str) -> str:
        self.need_write()
        check_change(branch, files)
        repo = _project(full_name)
        try:
            tip = self.branch_sha(full_name, branch)
        except NotFound:
            tip = None
        if tip:
            commit = self.api.json("GET", f"{repo}/repository/commits/{tip}")
            changed = {d[k] for d in self._pages(f"{repo}/repository/commits/{tip}/diff") for k in ("old_path", "new_path")}
            return self._same_commit(full_name, tip, commit["parent_ids"], base_sha, changed, files, branch)
        modes = self._modes(full_name, check_sha(base_sha), set(files))
        actions: list[dict[str, Any]] = []
        for path, text in files.items():
            if modes.get(path, "100644") not in ("100644", "100755"):
                raise Invalid(f"{path} is a symbolic link, folder or submodule and cannot be changed.")
            if text is None:
                if path not in modes:
                    raise Conflict(f"{path} does not exist in the base commit.")
                actions.append({"action": "delete", "file_path": path})
            else:
                actions.append({"action": "update" if path in modes else "create", "file_path": path, "encoding": "base64",
                                "content": base64.b64encode(text.encode()).decode()})
        return self.api.json("POST", f"{repo}/repository/commits", json={
            "branch": branch, "start_sha": base_sha, "commit_message": message, "actions": actions, "stats": False})["id"]

    def open_pull_request(self, full_name: str, head: str, base: str, title: str, body: str) -> PullRequest:
        self.need_write()
        if not head.startswith(BRANCH_PREFIX):
            raise Invalid(f"Merge requests are only opened from {BRANCH_PREFIX} branches.")
        path = f"{_project(full_name)}/merge_requests"
        listed = self.api.json("GET", path, params={"source_branch": head, "target_branch": base, "state": "opened"})
        # A fork can have a branch of the same name.
        found = next((x for x in listed if x["source_project_id"] == x["target_project_id"]), None)
        mr = found or self.api.json("POST", path, json={
            "source_branch": head, "target_branch": base, "title": title[:250], "description": body[:65_000],
            "remove_source_branch": True})
        return PullRequest(mr["iid"], mr["web_url"], found is None)

    def set_status(self, full_name, sha, state, *, title, summary, url, branch=None) -> None:
        self.need_write()
        body = {"state": _STATES[state], "name": "OmniQA", "description": title[:255], "target_url": url[:255]}
        try:
            self.api.call("POST", f"{_project(full_name)}/statuses/{check_sha(sha)}",
                          json=body | ({"ref": branch} if branch else {}))
        except Invalid as e:
            if state != "running" or "Cannot transition status" not in e.message:
                raise  # GitLab refuses "running" twice, which is harmless

    def upsert_comment(self, full_name, number, name, body) -> None:
        self.need_write()
        marker = f"<!-- {name} -->"
        text = f"{marker}\n{body}"[:65_000]
        path = f"{_project(full_name)}/merge_requests/{int(number)}/notes"
        me = self.api.json("GET", "/user")["id"]
        for note in self._pages(path, sort="asc", order_by="created_at"):
            # A person could paste the marker, so only our own note is edited.
            if note["body"].startswith(marker) and note["author"]["id"] == me:
                self.api.call("PUT", f"{path}/{note['id']}", json={"body": text})
                return
        self.api.call("POST", path, json={"body": text})

    def ensure_webhook(self, full_name: str, url: str, secret: str) -> str:
        self.need_write()
        path = f"{_project(full_name)}/hooks"
        # `signing_token` exists since GitLab 19.0. Older servers ignore it and send only `token`.
        body = {"url": url, "token": plain_token(secret), "signing_token": secret, "push_events": True,
                "merge_requests_events": True, "deployment_events": True, "enable_ssl_verification": True}
        known = next((h["id"] for h in self._pages(path) if h["url"] == url), None)
        hook = self.api.json("PUT", f"{path}/{known}", json=body) if known else self.api.json("POST", path, json=body)
        return str(hook["id"])

    def remove_webhook(self, full_name: str, external_id: str) -> None:
        self.api.call("DELETE", f"{_project(full_name)}/hooks/{int(external_id)}")


def plain_token(secret: str) -> str:
    """Sent as plain text in X-Gitlab-Token, so it must not reveal the signing key."""
    return hashlib.sha256(b"token:" + secret.encode()).hexdigest()


def verify_webhook(secret: str, body: bytes, headers: Mapping[str, str], now: float | None = None) -> bool:
    """The signature when there is one (GitLab 19 and later), else the secret token."""
    signatures = headers.get("webhook-signature", "")
    if not secret:
        return False
    if not signatures:
        return hmac.compare_digest(plain_token(secret).encode(), headers.get("x-gitlab-token", "").encode())
    stamp = headers.get("webhook-timestamp", "")
    if not stamp.isdigit() or abs((now or time.time()) - int(stamp)) > 300:
        return False
    key = base64.b64decode(secret.removeprefix("whsec_"))
    mac = hmac.new(key, f"{headers.get('webhook-id', '')}.{stamp}.".encode() + body, hashlib.sha256).digest()
    expected = b"v1," + base64.b64encode(mac)
    return any(hmac.compare_digest(expected, s.encode()) for s in signatures.split(" "))


def oauth_client(base_url: str) -> Rest:
    return Rest("GitLab", "gitlab", base_url, {})


def host_name(base_url: str) -> str:
    return urlsplit(base_url).netloc
