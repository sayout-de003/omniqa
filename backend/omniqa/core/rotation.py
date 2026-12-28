"""Re-encrypt stored secrets with the current key. Used by `python -m omniqa.admin rotate-keys` and when an
organisation starts or stops using its own key.

Each batch is one transaction, and a row that already has the current prefix is skipped, so the work can be stopped
and started again at any point and new secrets can be written meanwhile.
"""

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import select, update

from ..db import models as m
from .crypto import current_prefix, decrypt, encrypt
from .errors import Unavailable
from .tenancy import system_session

BATCH = 100


@dataclass(frozen=True)
class Stored:
    """One encrypted column. `purpose` is the prefix given to encrypt(); the row id follows it."""

    model: type
    purpose: str
    column: str = "secret"
    json_key: str | None = None
    owner: str = "organization_id"  # for accounts, which belong to no organisation, the user id takes its place
    row: str = "id"


STORED = (
    Stored(m.Integration, "integration"),
    Stored(m.WebhookEndpoint, "webhook"),
    Stored(m.TestAccount, "account"),
    Stored(m.DatabaseConnection, "database"),
    Stored(m.TestJob, "job", column="payload", json_key="_token"),
    Stored(m.SsoConnection, "sso"),
    Stored(m.SsoFlow, "ssoflow"),
    Stored(m.UserMfa, "totp", owner="user_id", row="user_id"),
)


def _expr(s: Stored):
    c = getattr(s.model, s.column)
    return c[s.json_key].astext if s.json_key else c


def remaining(organization_id: str | None = None) -> Counter:
    """How many values need each key: {"v2:1:": 12, ...}."""
    out: Counter = Counter()
    with system_session() as db:
        for s in STORED:
            q = select(_expr(s)).where(_expr(s).is_not(None))
            if organization_id:
                q = q.where(getattr(s.model, s.owner) == organization_id)
            for value in db.scalars(q.execution_options(yield_per=1000)):
                out[value[: value.rfind(":") + 1]] += 1
    return out


def _prefix(org_id: str) -> str | None:
    try:
        return current_prefix(org_id)
    except Unavailable:  # the customer's key is switched off; the other organisations go on
        return None


def reencrypt(organization_id: str | None = None) -> Iterator[tuple[str, int, int]]:
    """Yields (table, changed, failed) after every batch. A failed row keeps its old value and is reported."""
    for s in STORED:
        after, table = "", s.model.__tablename__
        while True:
            changed = failed = 0
            with system_session() as db:
                owner, row_id = getattr(s.model, s.owner), getattr(s.model, s.row)
                q = select(s.model.id, owner, row_id, _expr(s)).where(s.model.id > after, _expr(s).is_not(None))
                if organization_id:
                    q = q.where(owner == organization_id)
                rows = db.execute(q.order_by(s.model.id).limit(BATCH).with_for_update()).all()
                if not rows:
                    break
                prefixes = {o: _prefix(o) for o in {r[1] for r in rows}}
                for id_, org_id, purpose_id, value in rows:
                    after = id_
                    if prefixes[org_id] is None:
                        failed += 1
                        continue
                    if value.startswith(prefixes[org_id]):
                        continue
                    purpose = f"{s.purpose}:{purpose_id}"
                    try:
                        fresh = encrypt(org_id, purpose, decrypt(org_id, purpose, value))
                    except Exception:  # noqa: S112 - one unreadable row must not stop the others; it is counted
                        failed += 1
                        continue
                    if s.json_key:
                        payload = db.scalar(select(getattr(s.model, s.column)).where(s.model.id == id_))
                        fresh = payload | {s.json_key: fresh}
                    # Not through the ORM: rotation must not look like an edit in updated_at.
                    db.execute(update(s.model.__table__).where(s.model.__table__.c.id == id_).values(
                        {s.column: fresh, "updated_at": s.model.__table__.c.updated_at}))
                    changed += 1
            yield table, changed, failed
