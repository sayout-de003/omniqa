"""Membership rules. Nobody can hand out, change or take away more access than they have themselves."""

from collections.abc import Iterable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ...core.context import Ctx
from ...core.errors import Conflict, Forbidden, Invalid, NotFound
from ...core.permissions import PERMISSIONS
from ...db.models import ApiKey, Membership, Role, now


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
    protect_last_owner(ctx.db, ctx.org_id, membership)
    # Otherwise their keys would work again if they were ever invited back.
    ctx.db.execute(update(ApiKey).where(
        ApiKey.organization_id == ctx.org_id, ApiKey.created_by == membership.user_id, ApiKey.revoked_at.is_(None),
    ).values(revoked_at=now()))
    ctx.db.delete(membership)
