from datetime import timedelta
from pathlib import PurePosixPath, PureWindowsPath
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from omniqa_contracts.enums import Operation
from omniqa_contracts.protocol import ConnectionCheckInput, RepositorySource
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ...core.config import get_settings
from ...core.errors import AppError, Conflict, Forbidden, Invalid, NotFound, Unavailable
from ...core.ids import new_id
from ...db.models import Integration, Repository, TestJob, WorkerAgent, now
from ..environments.service import looks_private

_STATE_AUDIENCE = "github-connect"
_STATE_MINUTES = 15


def require_github() -> None:
    s = get_settings()
    if not (s.github_app_id and s.github_app_slug and s.github_app_private_key.get_secret_value()
            and s.github_client_id and s.github_client_secret.get_secret_value()):
        raise Unavailable("GitHub is not set up on this server. An administrator must add the GitHub App's settings.",
                          code="github_not_configured")


def github_install_url(row: Integration, user_id: str) -> str:
    """`state` ties the round trip through GitHub to this person, organisation and pending integration."""
    s = get_settings()
    state = jwt.encode({"aud": _STATE_AUDIENCE, "org": row.organization_id, "sub": user_id, "intg": row.id,
                        "exp": now() + timedelta(minutes=_STATE_MINUTES)},
                       s.token_signing_key.get_secret_value(), algorithm="HS256")
    return f"{s.github_web_url}/apps/{s.github_app_slug}/installations/new?{urlencode({'state': state})}"


def read_state(state: str) -> dict:
    try:
        return jwt.decode(state, get_settings().token_signing_key.get_secret_value(), algorithms=["HS256"],
                          audience=_STATE_AUDIENCE, options={"require": ["exp", "sub", "org", "intg"]})
    except jwt.PyJWTError:
        raise Forbidden("This connection request has expired. Start again.", code="invalid_state") from None


def user_can_access_installation(code: str, installation_id: str) -> bool:
    """The installation id in the callback URL can be changed by anyone. Only the person's own GitHub
    authorisation shows that they have access to that installation."""
    s = get_settings()
    try:
        with httpx.Client(timeout=15, headers={"Accept": "application/json"}) as c:
            r = c.post(f"{s.github_web_url}/login/oauth/access_token", data={
                "client_id": s.github_client_id, "client_secret": s.github_client_secret.get_secret_value(),
                "code": code})
            token = r.json().get("access_token") if r.status_code == 200 else None
            if not token:
                return False
            for page in range(1, 11):
                r = c.get(f"{s.github_api_url}/user/installations", params={"per_page": 100, "page": page},
                          headers={"Authorization": f"Bearer {token}"})
                r.raise_for_status()
                found = r.json()["installations"]
                if any(str(i["id"]) == installation_id for i in found):
                    return True
                if len(found) < 100:
                    return False
    except (httpx.HTTPError, ValueError, KeyError):
        raise Unavailable("GitHub did not answer. Try again.", code="github_unavailable") from None
    return False


def available_repositories(row: Integration) -> list[dict]:
    from .connections import host_for

    return [r._asdict() for r in host_for(row).list_repositories()]


def check_clone_url(url: str) -> str:
    try:
        u = urlsplit(url.strip())
        ok = u.scheme == "https" and u.hostname and not u.username and not u.password and u.port in (None, 443)
    except ValueError:
        ok = False
    if not ok or u.query or u.fragment:
        raise Invalid("Use a plain https:// clone URL without a username, password or port.")
    if looks_private(u.hostname):
        raise Invalid("This host is not on the public internet. Use a local agent for it.", code="private_address")
    return url.strip()


def check_local_path(agent: WorkerAgent, path: str) -> str:
    """The agent decides which folders it shares, and checks the path again itself."""
    if agent.revoked_at:
        raise Conflict("This local agent was revoked.")
    if not agent.local_paths:
        raise Conflict("Start the agent with a shared folder first.", code="agent_shares_nothing")
    kind = PureWindowsPath if "\\" in path or path[1:2] == ":" else PurePosixPath
    p = kind(path)
    if not p.is_absolute() or ".." in p.parts:
        raise Invalid("Use a full path without '..'.")
    if not any(p.is_relative_to(kind(base)) for base in agent.local_paths):
        raise Invalid("The agent does not share this folder.", details={"shared": agent.local_paths})
    return str(p)


def repository_source(db: Session, repository_id: str, *, commit_sha: str | None = None,
                      branch: str | None = None) -> RepositorySource:
    """Where a worker gets the code. A GitHub token is made for this call: read-only, one repository, one hour.
    GitLab and Bitbucket cannot narrow a token, so the worker gets the connection's own current one."""
    repo = db.get(Repository, repository_id)
    if repo is None:
        raise NotFound("Repository not found")
    common = {"branch": branch or repo.default_branch, "commit_sha": commit_sha}
    if repo.provider == "local":
        return RepositorySource(local_path=repo.full_name, **common)
    if repo.provider == "git":
        return RepositorySource(clone_url=repo.full_name, **common)
    from .connections import repository_host

    host = repository_host(db, repo)
    return RepositorySource(clone_url=host.clone_url(repo.full_name), token=host.clone_token(repo.full_name),
                            git_user=host.git_user, **common)


def start_check(db: Session, repo: Repository) -> TestJob:
    """With `repository_id` the job queue fetches a fresh token at lease time and stores the outcome in
    `repo.state` when the job ends."""
    from ..jobs.service import enqueue

    source = repository_source(db, repo.id)
    repo.state, repo.state_detail = "validating", ""
    return enqueue(db, organization_id=repo.organization_id, project_id=repo.project_id, run_id=None,
                   environment_id=None, operation=Operation.CONNECTION_CHECK,
                   input=ConnectionCheckInput(source=source), repository_id=repo.id,
                   idempotency_key=f"check:repository:{repo.id}:{new_id('n')}", agent_id=repo.agent_id)


def check_repository(db: Session, repo: Repository) -> str | None:
    """Source hosts are checked right here through their API; the rest needs a worker. Returns the job id, if any."""
    from .connections import HOSTS, repository_host

    if repo.provider not in HOSTS:
        return start_check(db, repo).id
    try:
        host = repository_host(db, repo)
        host.clone_token(repo.full_name)
        host.branch_sha(repo.full_name, repo.default_branch)
    except AppError as e:
        repo.state, repo.state_detail = "insufficient_permissions", e.message
    else:
        repo.state, repo.state_detail = "ready", ""
    return None


def mark_installation(db: Session, installation_id: str, state: str, detail: str) -> int:
    """For GitHub's `installation` webhook (deleted, suspend, unsuspend). Needs a system session, because one
    installation can serve several organisations."""
    rows = db.scalars(update(Integration).where(
        Integration.kind == "github", Integration.external_id == installation_id, Integration.state != "disconnected",
    ).values(state=state, state_detail=detail).returning(Integration.id)).all()
    if rows and state != "connected":
        db.execute(update(Repository).where(Repository.integration_id.in_(rows)).values(
            state="revoked_access", state_detail=detail))
    return len(rows)


def github_integrations(db: Session, org_id: str) -> list[Integration]:
    return list(db.scalars(select(Integration).where(
        Integration.organization_id == org_id, Integration.kind == "github").order_by(Integration.id)))
