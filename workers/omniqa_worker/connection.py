"""Checks that an application or a repository can be reached before a project uses it."""

import base64
import os
import shutil
import subprocess
from urllib.parse import urlsplit

from omniqa_contracts.protocol import NetworkPolicy, RepositorySource

from .errors import WorkerError
from .http_client import HttpClient
from .proxy import FilteringProxy
from .runtime import JobContext


def check(ctx: JobContext) -> dict:
    results = []
    if ctx.input.base_url:
        results.append(_application(ctx, ctx.input.base_url))
    if ctx.input.source:
        results.append(_repository(ctx, ctx.input.source))
    if not results:
        return {"reachable": False, "detail": "There is nothing to check"}
    return {"reachable": all(ok for ok, _ in results), "detail": "; ".join(d for _, d in results)}


def _application(ctx: JobContext, url: str) -> tuple[bool, str]:
    http = HttpClient(ctx, url)
    try:
        with http.client() as c:
            r = http.fetch(c, "GET", url)
    except WorkerError as e:
        return False, str(e)
    if r.status >= 500:
        return False, f"The application answered with status {r.status}"
    return True, f"The application answered with status {r.status}"


def _repository(ctx: JobContext, s: RepositorySource) -> tuple[bool, str]:
    if s.local_path:
        try:
            path = ctx.allow_local_path(s.local_path)
        except WorkerError as e:
            return False, str(e)
        return (True, "The folder is readable") if path.is_dir() else (False, "The folder does not exist")
    url = urlsplit(s.clone_url or "")
    if url.scheme != "https" or not url.hostname:
        return False, "Repositories are cloned over https only"
    git = shutil.which("git")
    if not git:
        return False, "git is not installed on this worker"
    policy = NetworkPolicy(allowed_hosts=[url.netloc.rsplit("@", 1)[-1]],
                           allow_private=ctx.policy.network.allow_private)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(ctx.workdir), "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "https"}
    if s.token:  # through the environment, so that it does not show in the process list
        basic = base64.b64encode(f"x-access-token:{s.token}".encode()).decode()
        env |= {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}"}
    with FilteringProxy(policy) as proxy:
        try:
            r = subprocess.run([git, "-c", f"http.proxy={proxy.url}", "ls-remote", "--heads", "--", s.clone_url],  # noqa: S603
                               env=env, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return False, "The repository did not answer in time"
        if proxy.blocked:
            return False, "The repository host is not allowed"
    if r.returncode:
        return False, "The repository cannot be read. Check the address and the access permissions"
    if s.branch and f"refs/heads/{s.branch}" not in {line.split("\t")[-1] for line in r.stdout.splitlines()}:
        return False, f"The branch {s.branch} does not exist"
    return True, "The repository is readable"
