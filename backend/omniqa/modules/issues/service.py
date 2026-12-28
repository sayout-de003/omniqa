"""Findings as issues in Jira and Linear.

Status goes both ways without loops: each link remembers the last status of both sides, and only a side that has changed
since then is carried over. If both changed, the finding wins. A webhook only marks the link; the sweep, which runs every
minute, asks the tracker for the real status and retries failures.
"""

from typing import Any

import structlog
from omniqa_contracts.enums import FindingClassification
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ...adapters.trackers import Issue, Jira, Linear, Section, Tracker, check_site
from ...core.config import get_settings
from ...core.crypto import encrypt
from ...core.errors import AppError, Conflict, Invalid, NotFound
from ...core.ids import new_id
from ...core.tenancy import system_session, tenant_session
from ...db.models import AuditEvent, Finding, Integration, IssueLink, WebhookEndpoint, now
from ..integrations.connections import (
    _refused,
    endpoint_url,
    new_endpoint,
    seal,
    unseal,
)

log = structlog.get_logger()
KINDS = ("jira", "linear")
MAX_ATTEMPTS = 8
_FINISHED = ("verified_fixed", "dismissed")
_CLOSED = ("fixed", *_FINISHED)


def client(row: Integration) -> Tracker:
    if row.kind not in KINDS or row.state != "connected":
        raise Conflict("The issue tracker is not connected. Connect it again.", code="integration_not_connected")
    secret, refused = unseal(row), _refused(row.organization_id, row.id)
    if row.kind == "linear":
        return Linear(secret["token"], refused)
    return Jira(row.config["site"], row.config["api_base"], secret["email"], secret["token"], refused)


def connect(db: Session, org_id: str, *, kind: str, token: str, site: str | None, email: str | None,
            default_project: str | None) -> tuple[Integration, WebhookEndpoint, str | None]:
    """(row, webhook, secret to enter by hand). Checked against the service before it is stored."""
    config: dict[str, Any] = {"sync": True}
    if kind == "jira":
        if not site or not email:
            raise Invalid("Jira needs the site's address and the email of the account that made the token.")
        config["site"] = check_site(site)
        jira = Jira.connect(config["site"], email, token)
        config["api_base"], tracker, stored = jira.api_base, jira, {"email": email, "token": token}
        name = f"Jira ({config['site'].removeprefix('https://')})"
    else:
        tracker, stored, name = Linear(token), {"token": token}, "Linear"
    known = {p["id"] for p in tracker.projects()}
    if default_project and default_project not in known:
        raise NotFound("This project does not exist or the account cannot see it.")
    config["default_project"] = default_project or (next(iter(known)) if len(known) == 1 else None)
    row = Integration(id=new_id("intg"), organization_id=org_id, kind=kind, name=name[:120], state="connected", config=config)
    seal(row, stored)
    db.add(row)
    db.flush()
    hook, secret = new_endpoint(db, org_id, kind, name=row.name, integration_id=row.id)
    if isinstance(tracker, Linear):
        try:
            hook.external_id = tracker.create_webhook(endpoint_url(hook), secret)
            return row, hook, None
        except AppError as e:
            hook.detail = e.message
            return row, hook, None  # Linear makes the secret itself when a person adds the webhook
    hook.detail = "Add this webhook in Jira under System > Webhooks, for the event Issue updated, with the secret shown here."
    return row, hook, secret


def endpoint(db: Session, row: Integration) -> WebhookEndpoint | None:
    return db.scalar(select(WebhookEndpoint).where(WebhookEndpoint.integration_id == row.id, WebhookEndpoint.kind == row.kind))


def set_webhook_secret(db: Session, row: Integration, secret: str) -> None:
    hook = endpoint(db, row)
    if hook is None:
        raise NotFound("Webhook not found")
    hook.secret = encrypt(row.organization_id, f"webhook:{hook.id}", secret)
    hook.detail = ""


def disconnect(db: Session, row: Integration) -> None:
    hook = endpoint(db, row)
    if row.kind == "linear" and hook and hook.external_id:
        try:
            tracker = client(row)
            if isinstance(tracker, Linear):
                tracker.delete_webhook(hook.external_id)
        except AppError as e:
            log.info("webhook_not_removed", integration_id=row.id, code=e.code)
    db.delete(row)


# ---------------------------------------------------------------- issues
def _sections(f: Finding) -> list[Section]:
    out = [Section("Finding", f"{f.severity} · {f.classification.replace('_', ' ')} · {f.confidence} confidence")]
    for title, text in (("Description", f.description), ("Page", f.page_url), ("Expected", f.expected), ("Actual", f.actual),
                        ("Suggested fix", f.remediation)):
        if text:
            out.append(Section(title, text[:4000]))
    if f.reproduction:
        out.append(Section("Steps", [str(s)[:500] for s in f.reproduction[:50]]))
    return out


def _link(db: Session, f: Finding, row: Integration, issue: Issue) -> IssueLink:
    link = IssueLink(organization_id=f.organization_id, finding_id=f.id, integration_id=row.id, external_id=issue.id,
                     key=issue.key, url=issue.url, remote_status=issue.status[:120], remote_state=issue.state,
                     finding_status=f.status, synced_at=now())
    db.add(link)
    db.flush()
    return link


def existing(db: Session, f: Finding, row: Integration) -> IssueLink | None:
    from ..usage.service import lock

    lock(db, f.organization_id, f"issue:{f.id}:{row.id}")  # two clicks make one issue
    return db.scalar(select(IssueLink).where(IssueLink.finding_id == f.id, IssueLink.integration_id == row.id))


def create(db: Session, f: Finding, row: Integration, project: str | None) -> IssueLink:
    if link := existing(db, f, row):
        return link
    project = project or row.config.get("default_project")
    if not project:
        raise Invalid("Choose the project for this issue.", code="project_required")
    tracker, ref = client(row), f"omniqa-{f.id}"
    # An earlier attempt may have made the issue and then lost the answer.
    issue = tracker.find(ref) or tracker.create(
        project, f.title, _sections(f), f"{get_settings().dashboard_url}/projects/{f.project_id}/findings/{f.id}", ref)
    return _link(db, f, row, issue)


def attach(db: Session, f: Finding, row: Integration, key: str) -> IssueLink:
    if existing(db, f, row):
        raise Conflict("This finding already has an issue in this tracker.")
    return _link(db, f, row, client(row).get(key.strip()))


# ---------------------------------------------------------------- status
def remote_changed(db: Session, integration_id: str, external_id: str) -> None:
    db.execute(update(IssueLink).where(IssueLink.integration_id == integration_id, IssueLink.external_id == external_id)
               .values(check_remote=True, sync_attempts=0))


def reconcile(finding: str, finding_before: str, remote: str, remote_before: str, *, security: bool) -> tuple[str, bool | None]:
    """(new status of the finding, what to do with the issue: True = close, False = reopen, None = nothing)"""
    if finding != finding_before:
        if finding in _FINISHED and remote == "open":
            return finding, True
        if finding in ("open", "triaged") and finding_before in _CLOSED and remote == "done":
            return finding, False
        return finding, None
    if remote != remote_before:
        # Closing an issue only claims a fix; a later run verifies it. Security findings need someone with the
        # permission for them, which a tracker cannot tell us. "Won't do" is a decision to make in OmniQA.
        if remote == "done" and finding in ("open", "triaged") and not security:
            return "fixed", None
        if remote == "open" and finding in ("fixed", "verified_fixed"):
            return "open", None
    return finding, None


def sync_link(db: Session, link_id: str) -> None:
    link = db.scalar(select(IssueLink).where(IssueLink.id == link_id).with_for_update(skip_locked=True))
    if link is None:
        return
    f = db.scalar(select(Finding).where(Finding.id == link.finding_id).with_for_update())
    row = db.get(Integration, link.integration_id)
    try:
        tracker = client(row)
        issue = tracker.get(link.external_id)
        status, close = reconcile(f.status, link.finding_status, issue.state, link.remote_state,
                                  security=f.classification == FindingClassification.SECURITY_VULNERABILITY)
        if close is not None:
            issue = tracker.move(link.external_id, done=close)
    except AppError as e:
        link.sync_attempts = MAX_ATTEMPTS if isinstance(e, NotFound) or e.code == "no_transition" else link.sync_attempts + 1
        link.last_error = e.message[:500]
        return
    if status != f.status:
        db.add(AuditEvent(organization_id=f.organization_id, actor_type="system", actor_id=row.kind, action="finding.synced",
                          target_type="finding", target_id=f.id, data={"from": f.status, "to": status, "issue": link.key}))
        f.status = status
    link.finding_status, link.remote_state, link.remote_status = status, issue.state, issue.status[:120]
    link.check_remote, link.sync_attempts, link.last_error, link.synced_at = False, 0, "", now()


def sync_issues(limit: int = 100) -> int:
    """Every link where one side may have changed. Called every minute."""
    wait = func.make_interval(0, 0, 0, 0, 0, 0, 60 * func.power(2, IssueLink.sync_attempts))
    with system_session() as db:
        due = db.execute(select(IssueLink.organization_id, IssueLink.id).join(Finding, Finding.id == IssueLink.finding_id).join(
            Integration, Integration.id == IssueLink.integration_id).where(
            Integration.state == "connected", Integration.config["sync"].astext == "true", IssueLink.sync_attempts < MAX_ATTEMPTS,
            or_(IssueLink.check_remote, Finding.status != IssueLink.finding_status),
            or_(IssueLink.sync_attempts == 0, IssueLink.updated_at + wait < func.now()),
        ).order_by(IssueLink.updated_at).limit(limit)).all()
    for org_id, link_id in due:
        with tenant_session(org_id) as db:
            sync_link(db, link_id)
    return len(due)
