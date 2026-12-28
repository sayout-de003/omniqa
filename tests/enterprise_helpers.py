from types import SimpleNamespace

from omniqa.core.ids import new_id
from omniqa.core.tenancy import system_session
from omniqa.db import models as m
from omniqa.modules.auth.service import start_session
from sqlalchemy import select

CSRF = {"X-OmniQA-CSRF": "1"}
DASHBOARD = "http://127.0.0.1:5273"


def sign_in(client, user_id: str, **kw) -> None:
    with system_session() as db:
        token = start_session(db, user_id, ip="", user_agent="", **kw)
    client.cookies.clear()
    client.cookies.set("omniqa_session", token)


def enterprise(org, domain: str | None = None) -> SimpleNamespace:
    """Puts the organisation on the Enterprise plan, with a verified domain of its own."""
    domain = domain or f"{new_id('d').replace('_', '-')}.example"
    with system_session() as db:
        db.scalar(select(m.Subscription).where(m.Subscription.organization_id == org.org_id)).plan = "enterprise"
        db.add(m.VerifiedDomain(organization_id=org.org_id, domain=domain, challenge="c", verified_at=m.now()))
    org.domain, org.url = domain, f"/api/v1/organizations/{org.org_id}"
    return org


def role_id(org, key: str) -> str:
    with system_session() as db:
        return db.scalar(select(m.Role.id).where(m.Role.organization_id == org.org_id, m.Role.key == key))


def role_of(org, email: str) -> str | None:
    with system_session() as db:
        return db.scalar(select(m.Role.key).join(m.Membership, m.Membership.role_id == m.Role.id).join(
            m.User, m.User.id == m.Membership.user_id).where(m.Membership.organization_id == org.org_id, m.User.email == email))


def add_member(org, email: str, role: str = "viewer", **user) -> str:
    with system_session() as db:
        row = db.scalar(select(m.User).where(m.User.email == email)) or m.User(email=email, name="Member", **user)
        db.add(row)
        db.flush()
        r = db.scalar(select(m.Role).where(m.Role.organization_id == org.org_id, m.Role.key == role))
        db.add(m.Membership(organization_id=org.org_id, user_id=row.id, role_id=r.id))
        return row.id
