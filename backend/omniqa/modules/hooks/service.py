"""Webhooks that arrive at /api/v1/hooks/<id>. The id finds the tenant; the signature proves the sender."""

import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from typing import Any

import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from ...adapters import github, gitlab
from ...core.errors import AppError, Invalid, NotFound, Unauthenticated
from ...core.tenancy import system_session, tenant_session
from ...db import models as m
from ..ci import events
from ..integrations.connections import endpoint_secret
from ..notifications.service import signature

log = structlog.get_logger()
TOLERANCE = 300  # seconds


class Deployment(BaseModel):
    """What a pipeline sends to a deployment trigger. Everything is optional: the trigger names the environment."""

    model_config = ConfigDict(extra="ignore")
    commit: str | None = Field(None, pattern=r"^[0-9a-f]{7,64}$")
    branch: str | None = Field(None, max_length=200)
    version: str | None = Field(None, max_length=120)


def verify(kind: str, secret: str, body: bytes, headers: Mapping[str, str], now: float | None = None) -> bool:
    now = now or time.time()
    if kind == "gitlab":
        return gitlab.verify_webhook(secret, body, headers, now)
    if kind in ("bitbucket", "jira"):
        return github.verify_webhook(secret, body, headers.get("x-hub-signature", ""))  # the same format
    if kind == "linear":
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), headers.get("linear-signature", "").encode()):
            return False
        try:
            return abs(now - json.loads(body)["webhookTimestamp"] / 1000) <= TOLERANCE
        except (ValueError, KeyError, TypeError):
            return False
    if kind == "deploy":
        given = headers.get("x-omniqa-signature", "")
        stamp = given.removeprefix("t=").split(",", 1)[0]
        if not (stamp.isascii() and stamp.isdigit()) or abs(now - int(stamp)) > TOLERANCE:
            return False
        return hmac.compare_digest(signature(secret, int(stamp), body).encode(), given.encode())
    return False


def receive(endpoint_id: str, headers: Mapping[str, str], body: bytes) -> list[str]:
    """Returns the ids of the runs that were started."""
    with system_session() as db:
        hook = db.scalar(select(m.WebhookEndpoint).join(m.Organization, m.Organization.id == m.WebhookEndpoint.organization_id)
                         .where(m.WebhookEndpoint.id == endpoint_id, m.Organization.deleted_at.is_(None)))
    if hook is None:
        raise NotFound("Webhook not found")
    if not verify(hook.kind, endpoint_secret(hook), body, headers):
        raise Unauthenticated("Invalid webhook signature")
    with tenant_session(hook.organization_id) as db:
        db.get_one(m.WebhookEndpoint, hook.id).last_received_at = m.now()
    try:
        payload = json.loads(body or b"{}")
        if not isinstance(payload, dict):
            raise TypeError
        if hook.kind == "deploy":
            return _deployed(hook, headers, body, Deployment.model_validate(payload))
        if hook.kind in ("jira", "linear"):
            _issue_changed(hook, payload)
            return []
        found = events.gitlab(payload) if hook.kind == "gitlab" else events.bitbucket(headers.get("x-event-key", ""), payload)
    except (ValueError, KeyError, TypeError, AttributeError, ValidationError):
        raise Invalid("The webhook payload has an unexpected format.") from None
    return _source_events(hook, found)


def _source_events(hook: m.WebhookEndpoint, found: list[events.Event]) -> list[str]:
    from ..ci.service import handle_events

    with tenant_session(hook.organization_id) as db:
        repo = db.get(m.Repository, hook.repository_id)
        name = repo.full_name.lower() if repo else None
    mine = [e for e in found if e.repository.lower() == name]
    if not mine:
        return []
    try:
        return handle_events(hook.organization_id, hook.repository_id, mine)
    except AppError as e:
        # GitLab turns a webhook off after a few refusals, and it cannot do anything about, say, a used-up budget.
        log.warning("webhook_run_refused", repository_id=hook.repository_id, error=e.message)
        return []


def _deployed(hook: m.WebhookEndpoint, headers: Mapping[str, str], body: bytes, d: Deployment) -> list[str]:
    from ..ci.service import start_deployment_run

    # The same delivery sent again finds the run that it started.
    named = headers.get("x-omniqa-delivery", "")
    unique = hashlib.sha256(named.encode() if named else headers["x-omniqa-signature"].encode() + body).hexdigest()[:32]
    run_id = start_deployment_run(hook.organization_id, hook.id, commit=d.commit, branch=d.branch, version=d.version, delivery=unique)
    return [run_id] if run_id else []


def _issue_changed(hook: m.WebhookEndpoint, payload: dict[str, Any]) -> None:
    from ..issues.service import remote_changed

    if hook.kind == "jira":
        external_id = str((payload.get("issue") or {}).get("id") or "")
    else:
        external_id = str((payload.get("data") or {}).get("id") or "") if payload.get("type") == "Issue" else ""
    if external_id:
        with tenant_session(hook.organization_id) as db:
            remote_changed(db, hook.integration_id, external_id)
