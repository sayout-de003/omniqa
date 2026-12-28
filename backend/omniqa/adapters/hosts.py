"""One interface for the services that hold customers' source code. The rest of the product uses only this.

There is deliberately no function that merges, pushes to an existing branch or deletes anything but our own webhook.
"""

import re
from abc import ABC, abstractmethod
from typing import Literal, NamedTuple

from ..core.errors import Conflict, Forbidden, Invalid, NotFound
from . import github

BRANCH_PREFIX = github.BRANCH_PREFIX
State = Literal["running", "passed", "failed", "cancelled", "neutral"]
MAX_CHANGED = 300  # more than this, or an incomplete list, means "run everything"
_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
_BRANCH = re.compile(r"omniqa/[A-Za-z0-9][A-Za-z0-9._/-]{0,180}")


class RemoteRepository(NamedTuple):
    full_name: str
    private: bool
    default_branch: str


class PullRequest(NamedTuple):
    number: int
    url: str
    created: bool


def check_sha(value: str) -> str:
    if not _SHA.fullmatch(value):
        raise Invalid("A full commit SHA is required.")
    return value


def check_change(branch: str, files: dict[str, str | None]) -> None:
    if not _BRANCH.fullmatch(branch) or ".." in branch or branch.endswith(("/", ".", ".lock")):
        raise Invalid(f"Repair branches must be named {BRANCH_PREFIX}<name>.")
    if not files:
        raise Invalid("There is nothing to commit.")
    for path in files:
        parts = path.split("/")
        if not path or {"", "..", ".git"} & set(parts) or re.search(r'[\x00-\x1f"\\]', path):
            raise Invalid(f"The path is not allowed: {path[:100]}")


class SourceHost(ABC):
    kind: str
    label: str
    git_user = "x-access-token"
    can_write = True

    def need_write(self) -> None:
        if not self.can_write:
            raise Forbidden(f"The {self.label} connection is read-only. Connect it again with write access.",
                            code="connection_read_only")

    @abstractmethod
    def list_repositories(self) -> list[RemoteRepository]: ...

    @abstractmethod
    def clone_url(self, full_name: str) -> str: ...

    @abstractmethod
    def clone_token(self, full_name: str) -> str: ...

    @abstractmethod
    def branch_sha(self, full_name: str, branch: str) -> str: ...

    def full_sha(self, full_name: str, sha: str) -> str:
        return sha

    @abstractmethod
    def get_file(self, full_name: str, path: str, ref: str) -> str: ...

    @abstractmethod
    def changed_files(self, full_name: str, base: str, head: str, number: int | None = None) -> list[str]:
        """Empty when the list is unknown or incomplete."""

    @abstractmethod
    def create_branch_with_patch(self, full_name: str, base_sha: str, branch: str, files: dict[str, str | None],
                                 message: str) -> str:
        """One commit on a new branch; None deletes a file. Repeating it returns the same commit."""

    @abstractmethod
    def open_pull_request(self, full_name: str, head: str, base: str, title: str, body: str) -> PullRequest: ...

    @abstractmethod
    def set_status(self, full_name: str, sha: str, state: State, *, title: str, summary: str, url: str,
                   branch: str | None = None) -> None: ...

    @abstractmethod
    def upsert_comment(self, full_name: str, number: int, name: str, body: str) -> None:
        """One comment per name, updated in place."""

    def ensure_webhook(self, full_name: str, url: str, secret: str) -> str:
        """Registers our address once. Returns the webhook's id there."""
        raise NotImplementedError

    def remove_webhook(self, full_name: str, external_id: str) -> None:
        raise NotImplementedError

    def _same_commit(self, full_name: str, sha: str, parents: list[str], base_sha: str, changed: set[str],
                     files: dict[str, str | None], branch: str) -> str:
        """The branch exists. Accept it only when it holds exactly this change."""
        same = parents == [base_sha] and changed == set(files)
        for path, text in files.items() if same else ():
            try:
                same = same and self.get_file(full_name, path, sha) == text
            except NotFound:
                same = same and text is None
        if not same:
            raise Conflict(f"The branch {branch} already exists with other content.")
        return sha


class GitHub(SourceHost):
    kind, label = "github", "GitHub"

    def __init__(self, installation_id: str, web_url: str):
        self.installation_id, self.web_url = installation_id, web_url
        self._tokens: dict[str, str] = {}

    def _token(self, full_name: str, **permissions: str) -> str:
        """Made per object and purpose: one repository, one hour, only these permissions."""
        key = f"{full_name}|{sorted(permissions.items())}"
        if key not in self._tokens:
            self._tokens[key] = github.GitHubApp().installation_token(
                self.installation_id, repositories=[full_name.split("/")[-1]], permissions=permissions)
        return self._tokens[key]

    def list_repositories(self) -> list[RemoteRepository]:
        token = github.GitHubApp().installation_token(self.installation_id)
        return [RemoteRepository(r["full_name"], bool(r.get("private")), r.get("default_branch") or "main")
                for r in github.list_repositories(token)]

    def clone_url(self, full_name: str) -> str:
        return f"{self.web_url}/{full_name}.git"

    def clone_token(self, full_name: str) -> str:
        return self._token(full_name, contents="read", metadata="read")

    def branch_sha(self, full_name: str, branch: str) -> str:
        return github.branch_sha(self._token(full_name, contents="read"), full_name, branch)

    def get_file(self, full_name: str, path: str, ref: str) -> str:
        return github.get_file(self._token(full_name, contents="read"), full_name, path, ref)

    def changed_files(self, full_name: str, base: str, head: str, number: int | None = None) -> list[str]:
        files = github.changed_files(self._token(full_name, contents="read"), full_name, base, head)
        return files if len(files) < MAX_CHANGED else []  # GitHub cuts the list at 300

    def create_branch_with_patch(self, full_name, base_sha, branch, files, message) -> str:
        return github.create_branch_with_patch(self._token(full_name, contents="write", pull_requests="write"), full_name,
                                               base_sha, branch, files, message)

    def open_pull_request(self, full_name, head, base, title, body) -> PullRequest:
        pr = github.open_pull_request(self._token(full_name, contents="write", pull_requests="write"), full_name, head, base,
                                      title, body)
        return PullRequest(pr["number"], pr["html_url"], pr["created"])

    def set_status(self, full_name, sha, state, *, title, summary, url, branch=None) -> None:
        conclusion = {"running": None, "passed": "success", "failed": "failure"}.get(state, state)
        github.create_check_run(self._token(full_name, checks="write", pull_requests="write"), full_name, head_sha=sha,
                                name="OmniQA", conclusion=conclusion, details_url=url, title=title, summary=summary)

    def upsert_comment(self, full_name, number, name, body) -> None:
        github.upsert_pr_comment(self._token(full_name, checks="write", pull_requests="write"), full_name, number,
                                 marker=f"<!-- {name} -->", body=body)
