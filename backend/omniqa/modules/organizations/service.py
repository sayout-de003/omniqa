import json
import re
import secrets
from collections.abc import Iterator
from datetime import timedelta

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.errors import Conflict
from ...core.permissions import DEFAULT_ROLES
from ...core.storage import get_storage
from ...core.tenancy import system_session, tenant_session
from ...db import models as m

# Never exported: ciphertext and token hashes are of no use to the customer and only add risk.
_SECRET_COLUMNS = {"secret", "token_hash", "token_hint", "state_hash", "browser_hash", "wrapped_key"}
_TERMINAL = ("completed", "partial", "failed", "cancelled")


def create(db: Session, *, name: str, user_id: str) -> m.Organization:
    """Needs a system session: the tenant does not exist yet."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "org"
    taken = db.scalar(select(m.Organization.id).where(m.Organization.slug == base))
    org = m.Organization(name=name, slug=f"{base}-{secrets.token_hex(4)}" if taken else base)
    db.add(org)
    try:
        db.flush()
    except IntegrityError:
        raise Conflict("That name was just taken. Try again.") from None
    roles = {k: m.Role(organization_id=org.id, key=k, name=k.replace("_", " ").capitalize(),
                       permissions=sorted(p), built_in=True) for k, p in DEFAULT_ROLES.items()}
    db.add_all([*roles.values(), m.Workspace(organization_id=org.id, name="Default"),
                m.Subscription(organization_id=org.id, plan="free")])
    db.flush()
    db.add_all([
        m.Membership(organization_id=org.id, user_id=user_id, role_id=roles["owner"].id),
        m.AuditEvent(organization_id=org.id, actor_type="user", actor_id=user_id, action="organization.created",
                     target_type="organization", target_id=org.id),
    ])
    return org


def export(org_id: str) -> Iterator[str]:
    """Newline-delimited JSON, one row per line. Uses its own tenant session because it outlives the request's."""
    with tenant_session(org_id) as db:
        for table in [m.Organization.__table__, *(m.Base.metadata.tables[t] for t in m.TENANT_TABLES)]:
            columns = [c for c in table.columns if c.name not in _SECRET_COLUMNS]
            owner = table.c.id if table.name == "organizations" else table.c.organization_id
            for row in db.execute(select(*columns).where(owner == org_id).execution_options(yield_per=500)):
                yield json.dumps({"table": table.name, "row": dict(row._mapping)}, default=str) + "\n"


def soft_delete(db: Session, org: m.Organization) -> None:
    """Access ends now. `purge_deleted` erases the data after the grace period."""
    t = m.now()
    org.deleted_at = t
    for model in (m.ApiKey, m.WorkerAgent, m.Invitation, m.ScimToken):
        db.execute(update(model).where(model.organization_id == org.id, model.revoked_at.is_(None)).values(revoked_at=t))
    db.execute(update(m.Integration).where(m.Integration.organization_id == org.id).values(
        secret=None, state="revoked", state_detail="The organization was deleted."))
    db.execute(update(m.SsoConnection).where(m.SsoConnection.organization_id == org.id).values(
        secret=None, enabled=False))
    db.execute(delete(m.VerifiedDomain).where(m.VerifiedDomain.organization_id == org.id))
    db.execute(delete(m.TestAccount).where(m.TestAccount.organization_id == org.id))
    db.execute(delete(m.DatabaseConnection).where(m.DatabaseConnection.organization_id == org.id))
    db.execute(update(m.Schedule).where(m.Schedule.organization_id == org.id).values(enabled=False))
    db.execute(update(m.TestRun).where(m.TestRun.organization_id == org.id, m.TestRun.status.not_in(_TERMINAL))
               .values(cancel_requested=True))


def purge_deleted(grace_days: int = 30) -> int:
    """Erase organisations deleted more than `grace_days` ago. Call it from a daily schedule."""
    with system_session() as db:
        ids = db.scalars(select(m.Organization.id).where(
            m.Organization.deleted_at < m.now() - timedelta(days=grace_days))).all()
    for org_id in ids:
        with system_session() as db:
            keys = db.scalars(select(m.EvidenceAsset.storage_key).where(m.EvidenceAsset.organization_id == org_id)).all()
            for key in set(keys):  # objects first: if this fails, the rows still say what is left
                get_storage().delete(key)
            # These role_id columns are ON DELETE RESTRICT and would stop the cascade.
            db.execute(delete(m.SsoConnection).where(m.SsoConnection.organization_id == org_id))
            db.execute(delete(m.Membership).where(m.Membership.organization_id == org_id))
            db.execute(delete(m.Organization).where(m.Organization.id == org_id))
    return len(ids)
