"""Connections to source hosts: OAuth, stored credentials and the adapter that uses them.

An integration's `secret` is JSON, encrypted with purpose integration:<id>:
  {"token"}                                                     an access token that a person created
  {"token", "refresh_token", "expires_at", "client_secret"?}    OAuth; the client secret only for a self-managed GitLab
"""

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import jwt
import structlog
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from ...adapters import bitbucket, gitlab
from ...adapters.hosts import GitHub, SourceHost
from ...core.config import get_settings
from ...core.crypto import decrypt, encrypt
from ...core.errors import AppError, Conflict, Forbidden, Invalid, NotFound, Unavailable
from ...core.ids import new_id
from ...core.tenancy import tenant_session
from ...db.models import Integration, Repository, WebhookEndpoint, now
from ..environments.service import looks_private
from ..notifications.safe_http import check_target

log = structlog.get_logger()
HOSTS = ("github", "gitlab", "bitbucket")
LABELS = {"github": "GitHub", "gitlab": "GitLab", "bitbucket": "Bitbucket"}
_AUDIENCE = "source-host-connect"
_STATE_MINUTES = 15


def seal(row: Integration, value: dict[str, Any]) -> None:
    row.secret = encrypt(row.organization_id, f"integration:{row.id}", json.dumps(value))


def unseal(row: Integration) -> dict[str, Any]:
    if not row.secret:
        raise _gone(row)
    return json.loads(decrypt(row.organization_id, f"integration:{row.id}", row.secret))


def _gone(row: Integration) -> Conflict:
    return Conflict(f"The {LABELS.get(row.kind, row.name)} connection is not active. Connect it again.",
                    code="integration_not_connected")


# ---------------------------------------------------------------- the adapter
def host_for(row: Integration, *, write: bool = False) -> SourceHost:
    if row.kind not in HOSTS or row.state not in ("connected", "ready"):
        raise _gone(row)
    if row.kind == "github":
        if not row.external_id:
            raise _gone(row)
        return GitHub(row.external_id, get_settings().github_web_url)
    can_write = row.config.get("access") != "read"
    refused = _refused(row.organization_id, row.id)
    token = access_token(row)
    if row.kind == "gitlab":
        host: SourceHost = gitlab.GitLab(row.config["base_url"], token, write=can_write, on_refused=refused)
    else:
        host = bitbucket.Bitbucket(token, repository=row.config.get("repository"), write=can_write, on_refused=refused)
    if write:
        host.need_write()
    return host


def repository_host(db: Session, repo: Repository, *, write: bool = False) -> SourceHost:
    row = db.get(Integration, repo.integration_id) if repo.integration_id else None
    if repo.provider not in HOSTS:
        raise Conflict("This needs a repository that is connected through GitHub, GitLab or Bitbucket.",
                       code="source_host_required")
    if row is None:
        raise Conflict(f"The {LABELS[repo.provider]} connection was removed. Connect it again.", code="integration_not_connected")
    return host_for(row, write=write)


def _refused(org_id: str, integration_id: str) -> Callable[[], None]:
    """The service answered 401. Recorded in its own transaction, because the caller's will be rolled back."""
    def mark() -> None:
        try:
            with tenant_session(org_id) as db:
                db.execute(text("set local lock_timeout = '3s'"))
                row = db.get(Integration, integration_id, with_for_update={"key_share": True})
                if row and row.state == "connected":
                    row.state, row.state_detail = "revoked_access", "The access was revoked or has expired. Connect it again."
        except OperationalError:
            log.warning("refused_state_not_saved", integration_id=integration_id)
    return mark


def access_token(row: Integration) -> str:
    """A valid token. OAuth tokens live two hours and GitLab's refresh tokens work once, so a refresh is serialised
    and committed at once, whatever happens to the caller's transaction."""
    current = unseal(row)
    if not _expired(current):
        return current["token"]
    failure: AppError | None = None
    with tenant_session(row.organization_id) as db:
        db.execute(text("set local lock_timeout = '20s'"))
        # Not FOR UPDATE: that would wait for a caller that has just added a repository of this integration.
        locked = db.scalar(select(Integration).where(Integration.id == row.id).with_for_update(key_share=True))
        if locked is None:
            raise _gone(row)
        current = unseal(locked)
        if _expired(current):
            try:
                current = _refresh(locked, current)
                seal(locked, current)
            except (Invalid, Forbidden):
                locked.state, locked.state_detail = "expired_credentials", "The access has ended. Connect it again."
                failure = _gone(row)
    if failure:
        raise failure
    return current["token"]


def _expired(value: dict[str, Any]) -> bool:
    return bool(value.get("refresh_token")) and value.get("expires_at", 0) < time.time() + 120


# ---------------------------------------------------------------- OAuth
def base_url(url: str | None) -> str:
    """The address of a GitLab server, without a trailing slash."""
    if not url:
        return gitlab.CLOUD
    url = check_target(url.strip().rstrip("/"))
    u = urlsplit(url)
    if u.query or u.fragment:
        raise Invalid("Use the plain address of your GitLab server.")
    if looks_private(u.hostname):
        raise Invalid("This GitLab server is not on the public internet. Use a local agent and a local folder instead.",
                      code="private_address")
    return f"https://{u.netloc.lower()}{u.path}"


def redirect_uri(kind: str) -> str:
    """The browser and the services outside reach the API through the dashboard's address."""
    return f"{get_settings().dashboard_url.rstrip('/')}/api/v1/integrations/{kind}/callback"


def _client(row: Integration, stored: dict[str, Any]) -> tuple[str, str]:
    s = get_settings()
    if row.config.get("client_id"):
        return row.config["client_id"], stored.get("client_secret", "")
    if row.kind == "gitlab":
        return s.gitlab_client_id, s.gitlab_client_secret.get_secret_value()
    return s.bitbucket_client_id, s.bitbucket_client_secret.get_secret_value()


def start_oauth(db: Session, org_id: str, user_id: str, kind: str, *, base: str | None = None, access: str = "write",
                client_id: str | None = None, client_secret: str | None = None) -> tuple[Integration, str]:
    """(pending integration, address to send the browser to)"""
    row = Integration(id=new_id("intg"), organization_id=org_id, kind=kind, name=LABELS[kind], state="pending_authorization")
    config: dict[str, Any] = {"auth": "oauth", "access": access}
    stored: dict[str, Any] = {"verifier": secrets.token_urlsafe(48)}
    if kind == "gitlab":
        config["base_url"] = base_url(base)
        if bool(client_id) != bool(client_secret):
            raise Invalid("Enter both the application id and its secret.")
        if client_id:
            config["client_id"], stored["client_secret"] = client_id, client_secret
        elif config["base_url"] != gitlab.CLOUD:
            raise Invalid("Create an OAuth application on your GitLab server and enter its id and secret, or use a project "
                          "access token.", code="client_required")
        if config["base_url"] != gitlab.CLOUD:
            row.name = f"GitLab ({gitlab.host_name(config['base_url'])})"
    row.config = config
    client, secret = _client(row, stored)
    if not client or not secret:
        raise Unavailable(f"Signing in with {LABELS[kind]} is not set up on this server. Use an access token instead.",
                          code=f"{kind}_not_configured")
    seal(row, stored)
    db.add(row)
    db.flush()
    state = jwt.encode({"aud": _AUDIENCE, "org": org_id, "sub": user_id, "intg": row.id, "kind": kind,
                        "exp": now() + timedelta(minutes=_STATE_MINUTES)},
                       get_settings().token_signing_key.get_secret_value(), algorithm="HS256")
    params = {"client_id": client, "response_type": "code", "state": state}
    if kind == "bitbucket":  # its scopes and callback address are set on the OAuth consumer
        return row, f"{bitbucket.WEB}/site/oauth2/authorize?{urlencode(params)}"
    challenge = base64.urlsafe_b64encode(hashlib.sha256(stored["verifier"].encode()).digest()).rstrip(b"=").decode()
    params |= {"redirect_uri": redirect_uri(kind), "scope": gitlab.SCOPES[access], "code_challenge": challenge,
               "code_challenge_method": "S256"}
    return row, f"{config['base_url']}/oauth/authorize?{urlencode(params)}"


def read_state(state: str, kind: str) -> dict[str, Any]:
    try:
        claims = jwt.decode(state, get_settings().token_signing_key.get_secret_value(), algorithms=["HS256"],
                            audience=_AUDIENCE, options={"require": ["exp", "sub", "org", "intg", "kind"]})
    except jwt.PyJWTError:
        claims = {}
    if claims.get("kind") != kind:
        raise Forbidden("This connection request has expired. Start again.", code="invalid_state")
    return claims


def finish_oauth(row: Integration, code: str) -> None:
    stored = unseal(row)
    seal(row, _exchange(row, stored, {"grant_type": "authorization_code", "code": code,
                                      **({"code_verifier": stored["verifier"]} if row.kind == "gitlab" else {})}))
    row.state, row.state_detail = "connected", ""


def _refresh(row: Integration, stored: dict[str, Any]) -> dict[str, Any]:
    return _exchange(row, stored, {"grant_type": "refresh_token", "refresh_token": stored["refresh_token"]})


def _exchange(row: Integration, stored: dict[str, Any], form: dict[str, str]) -> dict[str, Any]:
    client, secret = _client(row, stored)
    if row.kind == "gitlab":
        body = gitlab.oauth_client(row.config["base_url"]).json("POST", "/oauth/token", data=form | {
            "client_id": client, "client_secret": secret, "redirect_uri": redirect_uri("gitlab")})
    else:
        basic = base64.b64encode(f"{client}:{secret}".encode()).decode()
        body = bitbucket.oauth_client().json("POST", "/site/oauth2/access_token", data=form,
                                             headers={"Authorization": f"Basic {basic}"})
    if not body.get("access_token"):
        raise Invalid(f"{LABELS[row.kind]} did not return a token.")
    out = {"token": body["access_token"], "expires_at": int(time.time()) + int(body.get("expires_in") or 7200),
           "refresh_token": body.get("refresh_token") or stored.get("refresh_token")}
    return out | ({"client_secret": stored["client_secret"]} if stored.get("client_secret") else {})


# ---------------------------------------------------------------- access tokens
def connect_token(db: Session, org_id: str, kind: str, *, token: str, base: str | None, repository: str | None,
                  access: str) -> Integration:
    """Checked against the service before it is stored."""
    config: dict[str, Any] = {"auth": "token", "access": access}
    if kind == "gitlab":
        config["base_url"] = base_url(base)
        host: SourceHost = gitlab.GitLab(config["base_url"], token)
        name = "GitLab" if config["base_url"] == gitlab.CLOUD else f"GitLab ({gitlab.host_name(config['base_url'])})"
    else:
        if not repository:
            raise Invalid("Enter the repository of this access token, as workspace/repository.")
        config["repository"], name = repository, f"Bitbucket ({repository})"
        host = bitbucket.Bitbucket(token, repository=repository)
    if not host.list_repositories():
        raise Invalid("This token has no access to any project.", code="no_repositories")
    row = Integration(id=new_id("intg"), organization_id=org_id, kind=kind, name=name[:120], state="connected", config=config)
    seal(row, {"token": token})
    db.add(row)
    db.flush()
    return row


def disconnect(db: Session, row: Integration) -> None:
    """Removes our webhooks and gives an OAuth token back. Best effort: the service may already refuse us."""
    if row.kind not in ("gitlab", "bitbucket"):
        return
    for repo in db.scalars(select(Repository).where(Repository.integration_id == row.id)):
        remove_webhook(db, repo)
    if row.kind == "gitlab" and row.config.get("auth") == "oauth" and row.state == "connected":
        try:
            stored = unseal(row)
            client, secret = _client(row, stored)
            gitlab.oauth_client(row.config["base_url"]).call("POST", "/oauth/revoke", data={
                "client_id": client, "client_secret": secret, "token": access_token(row)})
        except AppError as e:
            log.info("oauth_token_not_revoked", integration_id=row.id, code=e.code)


# ---------------------------------------------------------------- webhooks
def new_endpoint(db: Session, org_id: str, kind: str, **values: Any) -> tuple[WebhookEndpoint, str]:
    """(row, secret). The secret has the format that GitLab's signing token needs; it suits the others too."""
    secret = "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()
    row = WebhookEndpoint(id=new_id("hook"), organization_id=org_id, kind=kind, **values)
    row.secret = encrypt(org_id, f"webhook:{row.id}", secret)
    db.add(row)
    db.flush()
    return row, secret


def endpoint_secret(row: WebhookEndpoint) -> str:
    return decrypt(row.organization_id, f"webhook:{row.id}", row.secret)


def endpoint_url(row: WebhookEndpoint) -> str:
    return f"{get_settings().dashboard_url.rstrip('/')}/api/v1/hooks/{row.id}"


def repository_endpoint(db: Session, repo: Repository) -> WebhookEndpoint | None:
    return db.scalar(select(WebhookEndpoint).where(WebhookEndpoint.repository_id == repo.id, WebhookEndpoint.kind == repo.provider))


def install_webhook(db: Session, repo: Repository) -> WebhookEndpoint:
    """Registers our address at GitLab or Bitbucket. When it refuses, `detail` says why and a person can add it by hand."""
    if repo.provider not in ("gitlab", "bitbucket"):
        raise Conflict("Only GitLab and Bitbucket repositories have their own webhook. GitHub uses the App's.", code="no_webhook")
    row = repository_endpoint(db, repo)
    if row is None:
        row, _ = new_endpoint(db, repo.organization_id, repo.provider, name=repo.full_name[:120], project_id=repo.project_id,
                              repository_id=repo.id, integration_id=repo.integration_id)
    try:
        row.external_id = repository_host(db, repo, write=True).ensure_webhook(repo.full_name, endpoint_url(row), endpoint_secret(row))
        row.detail = ""
    except AppError as e:
        row.detail = e.message
    return row


def remove_webhook(db: Session, repo: Repository) -> None:
    row = repository_endpoint(db, repo)
    if row is None:
        return
    if row.external_id:
        try:
            repository_host(db, repo, write=True).remove_webhook(repo.full_name, row.external_id)
        except (AppError, NotFound) as e:
            log.info("webhook_not_removed", repository_id=repo.id, code=e.code)
    db.delete(row)
    db.flush()
