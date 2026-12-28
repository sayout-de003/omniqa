"""Membership rules. Nobody can hand out, change or take away more access than they have themselves."""

from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ...core.context import Ctx
from ...core.errors import Conflict, Forbidden, Invalid, NotFound
from ...core.permissions import PERMISSIONS
from ...db.models import ApiKey, Membership, Role, User, UserSession, VerifiedDomain, now


def require_covers(ctx: Ctx, permissions: Iterable[str]) -> None:
    beyond = sorted(set(permissions) - ctx.permissions)
    if beyond:
        raise Forbidden("This needs access that you do not have yourself.", code="privilege_escalation",
                        details={"permissions": beyond})


def check_permission_names(permissions: Iterable[str]) -> list[str]:
    names = set(permissions)
    unknown = sorted(names - set(PERMISSIONS))
    if unknown:
        raise Invalid("Some permissions do not exist.", details={"permissions": unknown})
    return sorted(names)


def assignable_role(ctx: Ctx, role_id: str) -> Role:
    role = ctx.get(Role, role_id)
    require_covers(ctx, role.permissions)
    return role


def get_membership(ctx: Ctx, member_id: str) -> tuple[Membership, Role]:
    row = ctx.db.execute(
        select(Membership, Role).join(Role, Role.id == Membership.role_id)
        .where(Membership.id == member_id, Membership.organization_id == ctx.org_id)
    ).first()
    if not row:
        raise NotFound("Member not found")
    return row[0], row[1]


def protect_last_owner(db: Session, org_id: str, membership: Membership) -> None:
    """Locks the owner role row first, so that two owners cannot remove each other at the same moment."""
    owner = db.scalar(select(Role).where(Role.organization_id == org_id, Role.key == "owner").with_for_update())
    ids = db.scalars(select(Membership.id).where(
        Membership.organization_id == org_id, Membership.role_id == owner.id)).all()
    if membership.id in ids and len(ids) == 1:
        raise Conflict("An organization needs at least one owner. Make someone else an owner first.", code="last_owner")


def remove(ctx: Ctx, membership: Membership) -> None:
    remove_membership(ctx.db, membership)


def remove_membership(db: Session, membership: Membership) -> None:
    """Access ends with this transaction: every request checks the membership again, for sessions and API keys alike."""
    protect_last_owner(db, membership.organization_id, membership)
    # Otherwise their keys would work again if they were ever invited back.
    db.execute(update(ApiKey).where(
        ApiKey.organization_id == membership.organization_id, ApiKey.created_by == membership.user_id,
        ApiKey.revoked_at.is_(None)).values(revoked_at=now()))
    db.delete(membership)


def holds_domain(db: Session, org_id: str, email: str) -> bool:
    """Did this organisation prove that it owns the mailbox's domain?"""
    return bool(db.scalar(select(VerifiedDomain.id).where(
        VerifiedDomain.organization_id == org_id, VerifiedDomain.domain == email.rpartition("@")[2].lower(),
        VerifiedDomain.verified_at.is_not(None))))


def controls_account(db: Session, org_id: str, user: User) -> bool:
    """May this organisation act on the whole account? Not when the account also opens another organisation, unless the
    mailbox is this organisation's. Needs a system session."""
    elsewhere = db.scalar(select(Membership.id).where(
        Membership.user_id == user.id, Membership.organization_id != org_id).limit(1))
    return not elsewhere or holds_domain(db, org_id, user.email)


def end_sessions(db: Session, org_id: str, user: User) -> None:
    """Needs a system session."""
    q = update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
    if not controls_account(db, org_id, user):
        q = q.where(UserSession.limited_to_org_id == org_id)
    db.execute(q.values(revoked_at=now()))
