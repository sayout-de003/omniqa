"""Tenant-scoped database sessions.

Two engines, two PostgreSQL roles:
  app     subject to FORCE ROW LEVEL SECURITY. `tenant_session(org_id)` sets app.org_id for each transaction.
          Without it every tenant table looks empty and rejects writes.
  system  BYPASSRLS. Only for code that runs before a tenant is known: authentication, job lease,
          webhook routing and workflow bootstrap. Resolve the organisation, then use tenant_session.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import Session

from .config import get_settings


@lru_cache
def app_engine() -> Engine:
    return create_engine(get_settings().database_url_app, pool_pre_ping=True, pool_size=10, max_overflow=10)


@lru_cache
def system_engine() -> Engine:
    return create_engine(get_settings().database_url_system, pool_pre_ping=True, pool_size=5, max_overflow=5)


def open_tenant_session(org_id: str) -> Session:
    if not org_id:
        raise ValueError("org_id is required")
    s = Session(app_engine(), expire_on_commit=False)

    # Re-applied on every transaction, so a commit in the middle of a request keeps the scope.
    @event.listens_for(s, "after_begin")
    def _scope(_s, _tx, conn):
        conn.execute(text("select set_config('app.org_id', :o, true)"), {"o": org_id})

    s.info["org_id"] = org_id
    return s


@contextmanager
def _transaction(s: Session) -> Iterator[Session]:
    try:
        yield s
        s.commit()
    except BaseException:
        s.rollback()
        raise
    finally:
        s.close()


@contextmanager
def tenant_session(org_id: str) -> Iterator[Session]:
    """Commits on success, rolls back on error."""
    with _transaction(open_tenant_session(org_id)) as s:
        yield s


@contextmanager
def system_session() -> Iterator[Session]:
    with _transaction(Session(system_engine(), expire_on_commit=False)) as s:
        yield s
