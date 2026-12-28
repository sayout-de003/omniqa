"""GitHub REST client. It only moves data: nothing here clones, builds or runs code.

Every write goes to a new `omniqa/...` branch, a check run, a comment or a pull request. There is deliberately no
function that merges, pushes to an existing branch or deletes anything.
"""

import base64
import hashlib
import hmac
import re
import time
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx
import jwt
from omniqa_contracts import tracing

from ..core.config import get_settings
from ..core.errors import AppError, Conflict, Forbidden, Invalid, NotFound, RateLimited, Unavailable

BRANCH_PREFIX = "omniqa/"
_FULL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_BRANCH = re.compile(r"omniqa/[A-Za-z0-9][A-Za-z0-9._/-]{0,180}")
_MAX_CHECK_TEXT = 65_000


def _request(method: str, path: str, token: str, *, scheme: str = "Bearer", **kw) -> httpx.Response:
    headers = {"Authorization": f"{scheme} {token}", "Accept": "application/vnd.github+json",
               "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "omniqa"}
    url = path if path.startswith("https://") else get_settings().github_api_url.rstrip("/") + path
    error = "no answer"
    # Only reads are repeated: a lost reply to a write may have taken effect.
    for attempt in range(3 if method == "GET" else 1):
        if attempt:
            time.sleep(attempt)
        try:
            with tracing.outgoing(method, httpx.URL(url).host) as span:
                r = httpx.request(method, url, headers=headers, timeout=20, **kw)
                tracing.finished(span, r.status_code)
        except httpx.TransportError as e:
            error = type(e).__name__
            continue
        if r.status_code >= 500:
            error = str(r.status_code)
            continue
        if r.is_success:
            return r
        raise _error(r)
    raise Unavailable(f"GitHub did not answer ({error}). Try again.", code="github_unavailable")


def _error(r: httpx.Response) -> AppError:
    try:
        body = r.json()
        message = str(body.get("message", ""))[:300]
        details = body.get("errors")
    except (ValueError, AttributeError):
        message, details = "", None
    if r.status_code == 429 or (r.status_code == 403 and (
            r.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in message.lower())):
        return RateLimited("GitHub's rate limit was reached. Try again later.", code="github_rate_limited",
                           details={"retry_after": r.headers.get("retry-after"), "reset": r.headers.get("x-ratelimit-reset")})
    if r.status_code in (401, 403):
        return Forbidden(f"GitHub refused the request: {message}", code="github_forbidden")
    if r.status_code in (404, 410):
        return NotFound("GitHub cannot find this, or the app has no access to it.", code="github_not_found")
    if r.status_code == 409:
        return Conflict(f"GitHub reported a conflict: {message}", code="github_conflict")
    return Invalid(f"GitHub rejected the request: {message}", code="github_invalid", details=details)


def _repo(full_name: str) -> str:
    if not _FULL_NAME.fullmatch(full_name) or full_name.split("/")[1] in (".", ".."):
        raise Invalid("The repository name must look like owner/name.")
    return f"/repos/{full_name}"


def _sha(value: str) -> str:
    if not _SHA.fullmatch(value):
        raise Invalid("A full commit SHA is required.")
    return value


def _pages(path: str, token: str, key: str | None = None, limit: int = 50) -> Iterator[dict[str, Any]]:
    url: str | None = path
    for _ in range(limit):
        r = _request("GET", url, token)
        body = r.json()
        yield from body[key] if key else body
        url = r.links.get("next", {}).get("url")
        if not url:
            return
        if not url.startswith(get_settings().github_api_url.rstrip("/") + "/"):
            return  # the token must not follow a link to another host


class GitHubApp:
    """Authenticates as the app, and only to obtain short-lived installation tokens."""

    def __init__(self) -> None:
        s = get_settings()
        self.app_id, self._key = s.github_app_id, s.github_app_private_key.get_secret_value()
        if not (self.app_id and self._key):
            raise Unavailable("The GitHub App is not configured.", code="github_not_configured")

    def _jwt(self) -> str:
        now = int(time.time())
        # Issued a minute ago: GitHub rejects tokens from a clock that runs ahead.
        claims = {"iat": now - 60, "exp": now + 540, "iss": self.app_id}
        return jwt.encode(claims, self._key.replace("\\n", "\n"), algorithm="RS256")

    def installation(self, installation_id: str) -> dict[str, Any]:
        return _request("GET", f"/app/installations/{int(installation_id)}", self._jwt()).json()

    def installation_token(self, installation_id: str, repositories: list[str] | None = None,
                           permissions: dict[str, str] | None = None) -> str:
        """`repositories` are names without the owner. Narrow both arguments to what the call needs."""
        body = {k: v for k, v in (("repositories", repositories), ("permissions", permissions)) if v}
        r = _request("POST", f"/app/installations/{int(installation_id)}/access_tokens", self._jwt(), json=body)
        return r.json()["token"]


# ---------------------------------------------------------------- reading
def list_repositories(token: str) -> list[dict[str, Any]]:
    return list(_pages("/installation/repositories?per_page=100", token, "repositories"))


def branch_sha(token: str, full_name: str, branch: str) -> str:
    return _request("GET", f"{_repo(full_name)}/git/ref/heads/{quote(branch)}", token).json()["object"]["sha"]


def get_file(token: str, full_name: str, path: str, ref: str) -> str:
    """Text of one file at a commit or branch."""
    r = _request("GET", f"{_repo(full_name)}/contents/{quote(path)}", token, params={"ref": ref})
    body = r.json()
    if not isinstance(body, dict) or body.get("type") != "file" or body.get("encoding") != "base64":
        raise Invalid(f"{path} is not a text file that can be read.")
    try:
        return base64.b64decode(body["content"]).decode()
    except UnicodeDecodeError:
        raise Invalid(f"{path} is not a text file.") from None


def changed_files(token: str, full_name: str, base: str, head: str) -> list[str]:
    """Paths changed between two commits. GitHub lists at most 300."""
    r = _request("GET", f"{_repo(full_name)}/compare/{quote(base)}...{quote(head)}", token)
    return [f["filename"] for f in r.json().get("files", [])]


# ---------------------------------------------------------------- repair branches
def create_branch_with_patch(token: str, full_name: str, base_sha: str, branch: str, files: dict[str, str | None],
                             message: str) -> str:
    """One commit on a new branch. `files` maps path -> full new text, or None to delete. Returns the commit SHA.

    Repeating the call with the same content returns the existing commit; other content is a conflict.
    """
    repo = _repo(full_name)
    if not _BRANCH.fullmatch(branch) or ".." in branch or branch.endswith(("/", ".", ".lock")):
        raise Invalid(f"Repair branches must be named {BRANCH_PREFIX}<name>.")
    if not files:
        raise Invalid("There is nothing to commit.")
    base_tree = _request("GET", f"{repo}/git/commits/{_sha(base_sha)}", token).json()["tree"]["sha"]
    modes = _modes(token, repo, base_tree, set(files))
    entries: list[dict[str, Any]] = []
    for path, text in files.items():
        parts = path.split("/")
        if not path or path.startswith("/") or ".." in parts or ".git" in parts or "" in parts:
            raise Invalid(f"The path is not allowed: {path[:100]}")
        mode = modes.get(path, "100644")
        if mode not in ("100644", "100755"):
            raise Invalid(f"{path} is a symbolic link or submodule and cannot be changed.")
        if text is None:
            if path not in modes:
                raise Conflict(f"{path} does not exist in the base commit.")
            entries.append({"path": path, "mode": mode, "type": "blob", "sha": None})
            continue
        content = base64.b64encode(text.encode()).decode()
        blob = _request("POST", f"{repo}/git/blobs", token, json={"content": content, "encoding": "base64"}).json()
        entries.append({"path": path, "mode": mode, "type": "blob", "sha": blob["sha"]})
    tree = _request("POST", f"{repo}/git/trees", token, json={"base_tree": base_tree, "tree": entries}).json()["sha"]
    if tree == base_tree:
        raise Conflict("The patch does not change anything.")
    try:
        existing = branch_sha(token, full_name, branch)
    except NotFound:
        existing = None
    if existing:
        commit = _request("GET", f"{repo}/git/commits/{existing}", token).json()
        if commit["tree"]["sha"] == tree and [p["sha"] for p in commit["parents"]] == [base_sha]:
            return existing
        raise Conflict(f"The branch {branch} already exists with other content.")
    commit = _request("POST", f"{repo}/git/commits", token,
                      json={"message": message, "tree": tree, "parents": [base_sha]}).json()["sha"]
    _request("POST", f"{repo}/git/refs", token, json={"ref": f"refs/heads/{branch}", "sha": commit})
    return commit


def _modes(token: str, repo: str, tree: str, paths: set[str]) -> dict[str, str]:
    body = _request("GET", f"{repo}/git/trees/{tree}", token, params={"recursive": "1"}).json()
    found = {e["path"]: e["mode"] for e in body["tree"] if e["path"] in paths}
    if body.get("truncated") and set(found) != paths:
        # Too large to list at once: walk down to each path.
        for path in paths - set(found):
            node = tree
            parts = path.split("/")
            for i, part in enumerate(parts):
                level = _request("GET", f"{repo}/git/trees/{node}", token).json()["tree"]
                hit = next((e for e in level if e["path"] == part), None)
                if hit is None:
                    break
                node = hit["sha"]
                if i == len(parts) - 1:
                    found[path] = hit["mode"]
    return found


def open_pull_request(token: str, full_name: str, head: str, base: str, title: str, body: str) -> dict[str, Any]:
    """Returns {"number", "html_url", "state", "created"}. An open pull request for the same branches is reused."""
    repo = _repo(full_name)
    if not head.startswith(BRANCH_PREFIX):
        raise Invalid(f"Pull requests are only opened from {BRANCH_PREFIX} branches.")
    owner = full_name.split("/")[0]
    found = _request("GET", f"{repo}/pulls", token,
                     params={"head": f"{owner}:{head}", "base": base, "state": "open"}).json()
    pr = found[0] if found else _request("POST", f"{repo}/pulls", token, json={
        "title": title[:250], "head": head, "base": base, "body": body[:_MAX_CHECK_TEXT],
        "maintainer_can_modify": True}).json()
    return {"number": pr["number"], "html_url": pr["html_url"], "state": pr["state"], "created": not found}


def request_reviewers(token: str, full_name: str, number: int, reviewers: list[str]) -> None:
    _request("POST", f"{_repo(full_name)}/pulls/{int(number)}/requested_reviewers", token, json={"reviewers": reviewers})


# ---------------------------------------------------------------- results
def create_check_run(token: str, full_name: str, *, head_sha: str, name: str, conclusion: str | None, title: str,
                     summary: str, details_url: str | None = None,
                     annotations: list[dict[str, Any]] | None = None) -> int:
    """conclusion=None means in progress. A run of this name that is still in progress is updated, not duplicated."""
    repo = _repo(full_name)
    body: dict[str, Any] = {
        "name": name, "head_sha": _sha(head_sha), "status": "completed" if conclusion else "in_progress",
        "output": {"title": title[:250], "summary": summary[:_MAX_CHECK_TEXT] or title,
                   "annotations": (annotations or [])[:50]}}
    if conclusion:
        body["conclusion"] = conclusion
    if details_url:
        body["details_url"] = details_url
    listed = _request("GET", f"{repo}/commits/{head_sha}/check-runs", token, params={"check_name": name}).json()
    app_id = get_settings().github_app_id
    for run in listed.get("check_runs", []):
        if run["status"] != "completed" and str((run.get("app") or {}).get("id")) == app_id:
            body.pop("head_sha")
            return _request("PATCH", f"{repo}/check-runs/{run['id']}", token, json=body).json()["id"]
    return _request("POST", f"{repo}/check-runs", token, json=body).json()["id"]


def upsert_pr_comment(token: str, full_name: str, number: int, *, marker: str, body: str) -> int:
    """One comment per marker, edited in place. The marker is an HTML comment, so readers do not see it."""
    repo = _repo(full_name)
    text = f"{marker}\n{body}"[:_MAX_CHECK_TEXT]
    for c in _pages(f"{repo}/issues/{int(number)}/comments?per_page=100", token):
        # A person could paste the marker, so only a bot's comment is edited.
        if (c.get("body") or "").startswith(marker) and (c.get("user") or {}).get("type") == "Bot":
            return _request("PATCH", f"{repo}/issues/comments/{c['id']}", token, json={"body": text}).json()["id"]
    return _request("POST", f"{repo}/issues/{int(number)}/comments", token, json={"body": text}).json()["id"]


def verify_webhook(secret: str, body: bytes, signature: str) -> bool:
    if not secret or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())
