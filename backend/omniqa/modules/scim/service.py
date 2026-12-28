"""SCIM 2.0 provisioning (RFC 7643, 7644): the organisation's identity provider creates and removes members.

A SCIM token acts for one organisation and is held by a machine outside it, so it can do less than an owner:
- It only adds people whose email domain the organisation proved to own (modules/sso), as an existing account with that
  address belongs to a person, not to whoever holds a token.
- It never makes anyone an owner, never changes an owner's role, and cannot remove the last owner.
- A group gives a role only after a person in OmniQA mapped it.
Everything runs in a system session, because accounts and sessions are not tenant tables. `own` and every query filter
by organisation.
"""

import re
from typing import Any

from email_validator import EmailNotValidError, validate_email
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import AppError
from ...db.models import (
    AuditEvent,
    Membership,
    Role,
    ScimGroup,
    ScimGroupMember,
    ScimUser,
    SsoConnection,
    User,
    now,
)
from ..auth.service import claim_unverified
from ..members.service import end_sessions, holds_domain, remove_membership
from ..usage.service import check_count_limit, lock

USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
MAX_OPERATIONS = 1000


class ScimError(AppError):
    def __init__(self, status: int, message: str, scim_type: str | None = None):
        super().__init__(message)
        self.status, self.scim_type = status, scim_type


def invalid(message: str, scim_type: str = "invalidValue") -> ScimError:
    return ScimError(400, message, scim_type)


class Scim:
    """One request's database session and organisation."""

    def __init__(self, db: Session, org_id: str, *, actor_type: str, actor_id: str, ip: str):
        self.db, self.org_id, self.actor_type, self.actor_id, self.ip = db, org_id, actor_type, actor_id, ip
        lock(db, self.org_id, "scim")  # one change at a time: providers send them in parallel

    def own(self, model: type, id_: str) -> Any:
        row = self.db.scalar(select(model).where(model.id == id_, model.organization_id == self.org_id))
        if row is None:
            raise ScimError(404, f"{'Group' if model is ScimGroup else 'User'} {id_[:60]} was not found.")
        return row

    def audit(self, action: str, target_type: str, target_id: str, **data) -> None:
        self.db.add(AuditEvent(organization_id=self.org_id, actor_type=self.actor_type, actor_id=self.actor_id,
                               action=action, target_type=target_type, target_id=target_id, data=data, ip=self.ip))

    # ---------------------------------------------------------------- users
    def create_user(self, body: dict[str, Any]) -> ScimUser:
        name, email = _user_name(body), _email(body)
        if self.db.scalar(select(ScimUser.id).where(ScimUser.organization_id == self.org_id, ScimUser.user_name == name)):
            raise ScimError(409, "A user with this userName already exists.", "uniqueness")
        if not holds_domain(self.db, self.org_id, email):
            raise ScimError(403, f"The domain {email.rpartition('@')[2]} is not verified for this organization in OmniQA.")
        user = self.db.scalar(select(User).where(User.email == email).with_for_update())
        if user is None:
            user = User(email=email, name=_display_name(body), email_verified_at=now())
            self.db.add(user)
            self.db.flush()
        elif self.db.scalar(select(ScimUser.id).where(ScimUser.organization_id == self.org_id, ScimUser.user_id == user.id)):
            raise ScimError(409, "This person was already provisioned under another userName.", "uniqueness")
        row = ScimUser(organization_id=self.org_id, user_id=user.id, user_name=name, external_id=_text(body, "externalId", 300),
                       display_name=_display_name(body), active=_bool(body.get("active", True)))
        self.db.add(row)
        self.db.flush()
        if row.active:
            self._admit(row, user)
        self.audit("scim.user_created", "user", user.id, user_name=name, active=row.active)
        return row

    def _admit(self, row: ScimUser, user: User) -> None:
        if self._membership(user.id):
            return
        if user.disabled_at:
            raise ScimError(403, "This account is disabled in OmniQA.")
        if not holds_domain(self.db, self.org_id, user.email):
            raise ScimError(403, "The person's email domain is no longer verified for this organization in OmniQA.")
        check_count_limit(self.db, self.org_id, "members")
        claim_unverified(self.db, user)
        role = self._role_for(row)
        self.db.add(Membership(organization_id=self.org_id, user_id=user.id, role_id=role.id))
        self.db.flush()
        self.audit("member.joined", "user", user.id, role=role.key, method="scim")

    def _expel(self, row: ScimUser) -> None:
        user = self.db.get(User, row.user_id)
        if member := self._membership(user.id):
            remove_membership(self.db, member)  # raises Conflict for the last owner; also revokes API keys
            self.db.flush()
            self.audit("member.removed", "user", user.id, method="scim")
        end_sessions(self.db, self.org_id, user)

    def _membership(self, user_id: str) -> Membership | None:
        return self.db.scalar(select(Membership).where(
            Membership.organization_id == self.org_id, Membership.user_id == user_id).with_for_update())

    def set_user(self, row: ScimUser, *, body: dict[str, Any]) -> None:
        """Applies the attributes that are present. The email of the account never changes: it is what the person signs in
        with, possibly to other organisations too."""
        if "userName" in body:
            name = _user_name(body)
            if name != row.user_name and self.db.scalar(select(ScimUser.id).where(
                    ScimUser.organization_id == self.org_id, ScimUser.user_name == name)):
                raise ScimError(409, "A user with this userName already exists.", "uniqueness")
            row.user_name = name
        if "externalId" in body:
            row.external_id = _text(body, "externalId", 300)
        if "displayName" in body or "name" in body:
            row.display_name = _display_name(body) or row.display_name
        if "active" in body:
            active = _bool(body["active"])
            if active and not row.active:
                row.active = True
                self._admit(row, self.db.get(User, row.user_id))
            elif not active:
                self._expel(row)
                row.active = False
            self.db.flush()
        self.audit("scim.user_updated", "user", row.user_id, active=row.active, changed=sorted(k[:40] for k in body)[:20])

    def delete_user(self, row: ScimUser) -> None:
        self._expel(row)
        self.audit("scim.user_deleted", "user", row.user_id, user_name=row.user_name)
        self.db.delete(row)

    # ---------------------------------------------------------------- roles
    def _role_for(self, row: ScimUser) -> Role:
        """The mapped group with the most permissions decides, else the default role."""
        roles = self.db.scalars(
            select(Role).join(ScimGroup, ScimGroup.role_id == Role.id)
            .join(ScimGroupMember, ScimGroupMember.group_id == ScimGroup.id)
            .where(ScimGroupMember.scim_user_id == row.id, ScimGroup.organization_id == self.org_id,
                   Role.organization_id == self.org_id, Role.key != "owner")).all()
        if roles:
            return max(roles, key=lambda r: (len(r.permissions), r.key))
        return default_role(self.db, self.org_id)

    def refresh_roles(self, scim_user_ids: set[str]) -> None:
        for row in self.db.scalars(select(ScimUser).where(
                ScimUser.organization_id == self.org_id, ScimUser.id.in_(scim_user_ids), ScimUser.active)).all():
            member = self._membership(row.user_id)
            if member is None:
                continue
            old, new = self.db.get(Role, member.role_id), self._role_for(row)
            if old.key == "owner" or old.id == new.id:
                continue
            member.role_id = new.id
            self.audit("member.role_changed", "user", row.user_id, old=old.key, new=new.key, method="scim")

    # ---------------------------------------------------------------- groups
    def members(self, group: ScimGroup) -> list[ScimUser]:
        return list(self.db.scalars(select(ScimUser).join(ScimGroupMember, ScimGroupMember.scim_user_id == ScimUser.id).where(
            ScimGroupMember.group_id == group.id, ScimUser.organization_id == self.org_id).order_by(ScimUser.id)))

    def create_group(self, body: dict[str, Any]) -> ScimGroup:
        row = ScimGroup(organization_id=self.org_id, display_name=self._group_name(body, None),
                        external_id=_text(body, "externalId", 300))
        self.db.add(row)
        self.db.flush()
        self.set_members(row, _member_ids(body.get("members", [])))
        self.audit("scim.group_created", "scim_group", row.id, name=row.display_name)
        return row

    def _group_name(self, body: dict[str, Any], current: ScimGroup | None) -> str:
        name = _text(body, "displayName", 200)
        if not name:
            raise invalid("displayName is required.")
        q = select(ScimGroup.id).where(ScimGroup.organization_id == self.org_id, ScimGroup.display_name == name)
        if current is not None:
            q = q.where(ScimGroup.id != current.id)
        if self.db.scalar(q):
            raise ScimError(409, "A group with this displayName already exists.", "uniqueness")
        return name

    def set_members(self, group: ScimGroup, wanted: set[str]) -> None:
        self.change_members(group, add=wanted, remove={m.id for m in self.members(group)} - wanted)

    def change_members(self, group: ScimGroup, *, add: set[str], remove: set[str]) -> None:
        current = {m.id for m in self.members(group)}
        new = add - current
        found = set(self.db.scalars(select(ScimUser.id).where(
            ScimUser.organization_id == self.org_id, ScimUser.id.in_(new)))) if new else set()
        if new - found:
            raise invalid(f"Unknown member: {sorted(new - found)[0][:60]}.")
        self.db.add_all([ScimGroupMember(organization_id=self.org_id, group_id=group.id, scim_user_id=i) for i in sorted(new)])
        gone = current & remove
        for link in self.db.scalars(select(ScimGroupMember).where(
                ScimGroupMember.group_id == group.id, ScimGroupMember.scim_user_id.in_(gone))).all() if gone else []:
            self.db.delete(link)
        self.db.flush()
        if new or gone:
            self.refresh_roles(new | gone)
            self.audit("scim.group_members_changed", "scim_group", group.id, added=len(new), removed=len(gone))

    def update_group(self, group: ScimGroup, body: dict[str, Any]) -> None:
        if "displayName" in body:
            group.display_name = self._group_name(body, group)
        if "externalId" in body:
            group.external_id = _text(body, "externalId", 300)
        if "members" in body:
            self.set_members(group, _member_ids(body["members"]))
        self.db.flush()

    def delete_group(self, group: ScimGroup) -> None:
        affected = {m.id for m in self.members(group)}
        self.audit("scim.group_deleted", "scim_group", group.id, name=group.display_name)
        self.db.delete(group)
        self.db.flush()
        self.refresh_roles(affected)

    def patch_group(self, group: ScimGroup, body: dict[str, Any]) -> None:
        for op, path, value in operations(body):
            m = re.fullmatch(r'members\[value eq "([^"]{1,60})"\]', path, re.I)
            if m and op == "remove":
                self.change_members(group, add=set(), remove={m[1]})
            elif path.lower() == "members":
                if op == "add":
                    self.change_members(group, add=_member_ids(value), remove=set())
                elif op == "remove":
                    everyone = {x.id for x in self.members(group)}
                    self.change_members(group, add=set(), remove=_member_ids(value) if value else everyone)
                else:
                    self.set_members(group, _member_ids(value))
            elif op != "remove" and not path and isinstance(value, dict):
                if op == "add" and "members" in value:
                    value = dict(value)
                    self.change_members(group, add=_member_ids(value.pop("members")), remove=set())
                self.update_group(group, value)
            elif op != "remove" and path in ("displayName", "externalId"):
                self.update_group(group, {path: value})
            else:
                raise invalid(f"This change to {path[:60] or 'the group'} is not supported.", "invalidPath")

    def patch_user(self, row: ScimUser, body: dict[str, Any]) -> None:
        """Attributes that OmniQA does not store, such as phone numbers, are accepted and ignored: providers send whatever
        their mapping holds, and one unknown attribute must not stop a deactivation."""
        changes: dict[str, Any] = {}
        for op, path, value in operations(body):
            if op == "remove":
                if path == "externalId":
                    changes["externalId"] = None
                continue
            values = value if not path and isinstance(value, dict) else {path: value}
            for key, v in values.items():
                key = key.removeprefix(USER_SCHEMA + ":")
                if key in ("userName", "externalId", "displayName", "active"):
                    changes[key] = v
                elif key in ("name.formatted", "name.givenName", "name.familyName"):
                    changes["name"] = {**changes.get("name", {}), key.removeprefix("name."): v}
                elif key == "name" and isinstance(v, dict):
                    changes["name"] = v
        self.set_user(row, body=changes)


# ---------------------------------------------------------------- reading what providers send
def operations(body: dict[str, Any]) -> list[tuple[str, str, Any]]:
    """PATCH operations as (op, path, value). Microsoft Entra ID writes "Add" and "Replace" with a capital letter."""
    ops = body.get("Operations")
    if not isinstance(ops, list) or not ops or len(ops) > MAX_OPERATIONS:
        raise invalid("Operations must be a list with at least one operation.", "invalidSyntax")
    out = []
    for o in ops:
        op = str(o.get("op", "")).lower() if isinstance(o, dict) else ""
        path = (o.get("path") or "") if op else ""
        if op not in ("add", "replace", "remove") or not isinstance(path, str):
            raise invalid("Each operation needs op: add, replace or remove.", "invalidSyntax")
        if op == "remove" and not path:
            raise invalid("remove needs a path.", "noTarget")
        out.append((op, path, o.get("value")))
    return out


def _text(body: dict[str, Any], key: str, limit: int) -> str | None:
    v = body.get(key)
    if v is None or v == "":
        return None
    if not isinstance(v, str) or len(v) > limit or not v.isprintable():
        raise invalid(f"{key} is not valid.")
    return v.strip()


def _user_name(body: dict[str, Any]) -> str:
    name = _text(body, "userName", 254)
    if not name:
        raise invalid("userName is required.")
    return name.lower()  # RFC 7643: not case-sensitive


def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.lower() in ("true", "false"):  # Microsoft Entra ID sends "False"
        return v.lower() == "true"
    raise invalid("active must be true or false.")


def _email(body: dict[str, Any]) -> str:
    emails = [e for e in body.get("emails") or [] if isinstance(e, dict) and isinstance(e.get("value"), str)] \
        if isinstance(body.get("emails"), list) else []
    primary = next((e["value"] for e in emails if e.get("primary") in (True, "true", "True")), None)
    for candidate in (primary, body["userName"], *(e["value"] for e in emails)):
        try:
            if candidate:
                return validate_email(candidate, check_deliverability=False).normalized.lower()
        except EmailNotValidError:
            continue
    raise invalid("The user needs an email address, as userName or in emails.")


def _display_name(body: dict[str, Any]) -> str:
    n = body.get("name") if isinstance(body.get("name"), dict) else {}
    parts = [n.get("formatted")] if n.get("formatted") else [n.get("givenName"), n.get("familyName")]
    text = body.get("displayName") or " ".join(str(p) for p in parts if p)
    return "".join(c for c in str(text) if c.isprintable()).strip()[:120]


def _member_ids(value: Any) -> set[str]:
    items = [value] if isinstance(value, dict) else value
    if not isinstance(items, list) or not all(isinstance(m, dict) and isinstance(m.get("value"), str) for m in items):
        raise invalid("members must be a list of objects with a value.")
    return {m["value"] for m in items}


def parse_filter(text: str | None, allowed: tuple[str, ...]) -> tuple[str, str] | None:
    """Providers look records up by one attribute. Anything else is refused rather than answered wrongly."""
    if not text:
        return None
    m = re.fullmatch(r'\s*([A-Za-z:.0-9]+)\s+eq\s+"((?:[^"\\]|\\["\\])*)"\s*', text, re.I)
    name = next((a for a in allowed if m and m[1].rpartition(":")[2].lower() == a.lower()), None)
    if not name:
        raise invalid(f"Only these filters are supported: {', '.join(a + ' eq' for a in allowed)}.", "invalidFilter")
    return name, re.sub(r"\\(.)", r"\1", m[2])


def default_role(db: Session, org_id: str) -> Role:
    """The role of the active single sign-on connection, else the built-in viewer role, which can only read."""
    role_id = db.scalar(select(SsoConnection.default_role_id).where(
        SsoConnection.organization_id == org_id, SsoConnection.enabled))
    q = select(Role).where(Role.organization_id == org_id)
    return db.scalars(q.where(Role.id == role_id) if role_id else q.where(Role.key == "viewer")).one()
