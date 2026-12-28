"""Get a repository onto disk without running anything it contains.

The token only ever exists in the environment of the git process: not in argv, not in .git/config, not in
an error message.
"""

import base64
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from omniqa_contracts.enums import FailureClassification
from omniqa_contracts.protocol import RepositorySource

from ..errors import WorkerError

MAX_REPO_BYTES = 500 * 1024 * 1024
MAX_FILES = 20_000
FETCH_TIMEOUT = 300
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "bower_components", "vendor", ".venv", "venv", "env", "__pycache__",
    ".tox", ".nox", ".mypy_cache", ".pytest_cache", ".ruff_cache", "dist", "build", "out", "target", ".next",
    ".nuxt", ".turbo", "coverage", ".idea", ".vscode", "site-packages", ".gradle", "obj",
}
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./+@-]{0,199}")
_SHA = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")


class RepositoryError(WorkerError):
    def __init__(self, message: str, classification=FailureClassification.ENVIRONMENT_FAILURE, retryable=False):
        super().__init__(message)
        self.classification = classification
        self.retryable = retryable


def _git_env(home: Path, proxy_url: str | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_LFS_SKIP_SMUDGE": "1", "GIT_ALLOW_PROTOCOL": "https", "GIT_ASKPASS": "true",
        "GIT_CEILING_DIRECTORIES": str(home),
    }
    if proxy_url:
        env |= {"https_proxy": proxy_url, "HTTPS_PROXY": proxy_url}
    return env


_SAFE = [
    "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-c", "core.symlinks=false",
    "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "-c", "credential.helper=",
    # A redirect could carry the Authorization header to another host.
    "-c", "http.followRedirects=false", "-c", "submodule.recurse=false", "-c", "gc.auto=0",
]


def tree_size(root: Path) -> int:
    total = 0
    for base, _dirs, files in os.walk(root, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(base, f)).st_size
            except OSError:
                continue
    return total


def check_clone_url(url: str) -> str:
    """Returns the host. Only plain https URLs: no ssh, file, ext:: or embedded credentials."""
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise RepositoryError("Only https clone URLs without credentials are supported.",
                              FailureClassification.POLICY_BLOCKED)
    if re.search(r"[\s\x00-\x1f\\]", url):
        raise RepositoryError("The clone URL contains invalid characters.", FailureClassification.POLICY_BLOCKED)
    return u.hostname


def _run_git(args: list[str], cwd: Path, env: dict[str, str], secret: str | None, watch: Path | None,
             check: Callable[[], None]) -> str:
    log = cwd.parent / f".git-{time.monotonic_ns()}.log"
    deadline = time.monotonic() + FETCH_TIMEOUT
    try:
        with log.open("wb") as out:
            p = subprocess.Popen(["git", *_SAFE, *args], cwd=cwd, env=env, stdin=subprocess.DEVNULL,  # noqa: S603, S607
                                 stdout=out, stderr=subprocess.STDOUT)
            try:
                while p.poll() is None:
                    check()
                    if time.monotonic() > deadline:
                        raise RepositoryError("Fetching the repository took too long.",
                                              FailureClassification.TIMEOUT, retryable=True)
                    if watch and tree_size(watch) > MAX_REPO_BYTES:
                        raise RepositoryError(f"The repository is larger than {MAX_REPO_BYTES >> 20} MB.",
                                              FailureClassification.POLICY_BLOCKED)
                    try:
                        p.wait(0.25)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        text = log.read_text(errors="replace")[-2000:]
    finally:
        log.unlink(missing_ok=True)
    if p.returncode != 0:
        if secret:
            text = text.replace(secret, "[redacted]")
        text = re.sub(r"(?i)(authorization:?\s*)\S+(\s+\S+)?", r"\1[redacted]", text).strip()
        raise RepositoryError(f"git {args[0]} failed: {text[-500:]}", retryable="Could not resolve" in text)
    return text


def clone(source: RepositorySource, dest: Path, proxy_url: str | None, check: Callable[[], None]) -> str:
    """Shallow single-commit fetch. Returns the commit SHA."""
    check_clone_url(source.clone_url or "")
    origin = urlsplit(source.clone_url).netloc  # with the port, or git would not send the header
    if source.commit_sha:
        if not _SHA.fullmatch(source.commit_sha):
            raise RepositoryError("The commit must be a full SHA.", FailureClassification.TEST_DEFECT)
        ref = source.commit_sha
    elif source.branch:
        if not _REF.fullmatch(source.branch) or ".." in source.branch:
            raise RepositoryError("The branch name is not valid.", FailureClassification.TEST_DEFECT)
        ref = f"refs/heads/{source.branch}"
    else:
        ref = "HEAD"
    dest.mkdir(parents=True)
    env = _git_env(dest.parent, proxy_url)
    _run_git(["init", "--quiet", "--template="], dest, env, None, None, check)
    fetch_env = dict(env)
    basic = None
    if source.token:
        basic = base64.b64encode(f"{source.git_user}:{source.token}".encode()).decode()
        fetch_env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"http.https://{origin}/.extraHeader",
                      "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}
    _run_git(["fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules", "--", source.clone_url, ref],
             dest, fetch_env, basic, dest, check)
    _run_git(["checkout", "--quiet", "--detach", "FETCH_HEAD"], dest, env, None, dest, check)
    return head_commit(dest) or ref


def head_commit(root: Path) -> str | None:
    try:
        r = subprocess.run(["git", *_SAFE, "rev-parse", "--verify", "HEAD"], cwd=root, timeout=10,  # noqa: S603, S607
                           env=_git_env(root.parent), capture_output=True, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    sha = r.stdout.strip()
    return sha if r.returncode == 0 and _SHA.fullmatch(sha) else None


# Narrower than SKIP_DIRS: a project may have a package named build or env that its tests need.
NOT_COPIED = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "__pycache__", ".tox", ".nox", ".next"}


def copy_tree(src: Path, dest: Path) -> None:
    """Copies regular files only: a symlink could point outside the repository."""
    total = count = 0
    for base, dirs, files in os.walk(src, followlinks=False):
        dirs[:] = [d for d in dirs if d not in NOT_COPIED and not os.path.islink(os.path.join(base, d))]
        for f in files:
            s = Path(base, f)
            if s.is_symlink() or not s.is_file():
                continue
            total, count = total + s.stat().st_size, count + 1
            if total > MAX_REPO_BYTES or count > MAX_FILES:
                raise RepositoryError("The repository is too large to copy.", FailureClassification.POLICY_BLOCKED)
            d = dest / s.relative_to(src)
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(s, d)
            d.chmod(0o755 if os.access(s, os.X_OK) else 0o644)


def open_source(ctx, source: RepositorySource) -> tuple[Path, str | None]:
    """(root, commit). A local folder is used in place and only read."""
    if source.local_path:
        root = ctx.allow_local_path(source.local_path)
        if not root.is_dir():
            raise RepositoryError("The folder does not exist on the local agent's machine.")
        return root, head_commit(root)
    if not source.clone_url:
        raise RepositoryError("The job has no repository source.", FailureClassification.TEST_DEFECT)
    if not ctx.proxy_url:
        raise RepositoryError("The worker's network proxy is not running.",
                              FailureClassification.INFRASTRUCTURE_FAILURE, retryable=True)
    root = ctx.workdir / "repo"
    return root, clone(source, root, ctx.proxy_url, ctx.check_cancelled)
