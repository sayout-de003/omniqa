from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field
from sqlalchemy import func, select, true

from ...core.client_ip import client_ip
from ...core.config import get_settings
from ...core.context import Ctx, require
from ...core.crypto import hash_token, new_token
from ...core.errors import AppError, Conflict, Unauthenticated
from ...core.pagination import Page, PageOut, paginate
from ...core.tenancy import system_session
from ...db.models import Organization, Role, ScimGroup, ScimGroupMember, ScimToken, ScimUser, User, now
from ..auth.service import rate_limit
from ..sso.router import owner_only, starting_role
from .service import ERROR_SCHEMA, GROUP_SCHEMA, LIST_SCHEMA, USER_SCHEMA, Scim, parse_filter

Manager = Annotated[Ctx, Depends(require("org:manage"))]


# ---------------------------------------------------------------- settings, for people
manage = APIRouter(prefix="/organizations/{organization_id}/scim")


class TokenOut(BaseModel):
    id: str
    token_hint: str
    created_at: datetime
    last_used_at: datetime | None


class TokenCreated(TokenOut):
    token: str = Field(description="Shown only this once")


class ScimStatus(BaseModel):
    base_url: str = Field(description="Tenant URL to enter at the identity provider")
    tokens: list[TokenOut]
    active_users: int
    groups: int


class GroupOut(BaseModel):
    id: str
    name: str
    members: int
    role_id: str | None
    role_name: str | None


class GroupRoleIn(BaseModel):
    role_id: str | None = Field(description="Members of the group get this role. null = none. Not the owner role")


def _token(row: ScimToken) -> dict[str, Any]:
    return {f: getattr(row, f) for f in TokenOut.model_fields}


def _live_tokens(ctx: Ctx) -> list[ScimToken]:
    return list(ctx.db.scalars(select(ScimToken).where(
        ScimToken.organization_id == ctx.org_id, ScimToken.revoked_at.is_(None)).order_by(ScimToken.id)))


@manage.get("", response_model=ScimStatus)
def status(organization_id: str, ctx: Manager):
    def count(model: type, where) -> int:
        return ctx.db.scalar(select(func.count()).select_from(model).where(model.organization_id == ctx.org_id, where))

    return ScimStatus(base_url=_base(), tokens=[TokenOut(**_token(t)) for t in _live_tokens(ctx)],
                      active_users=count(ScimUser, ScimUser.active), groups=count(ScimGroup, true()))


@manage.post("/tokens", response_model=TokenCreated, status_code=201)
def create_token(organization_id: str, ctx: Manager):
    """Two tokens can be active, so that one can replace the other without a gap."""
    owner_only(ctx, "scim")
    if len(_live_tokens(ctx)) >= 2:
        raise Conflict("Two tokens are active. Revoke one first.")
    token, hashed = new_token("oqscim")
    row = ScimToken(organization_id=ctx.org_id, token_hash=hashed, token_hint=token[-4:], created_by=ctx.principal.user_id)
    ctx.db.add(row)
    ctx.db.flush()
    ctx.audit("scim.token_created", "scim_token", row.id)
    return TokenCreated(**_token(row), token=token)


@manage.delete("/tokens/{token_id}", status_code=204)
def revoke_token(organization_id: str, token_id: str, ctx: Manager):
    row = ctx.get(ScimToken, token_id)
    if row.revoked_at is None:
        row.revoked_at = now()
        ctx.audit("scim.token_revoked", "scim_token", row.id)


def _group_out(ctx: Ctx, row: ScimGroup) -> GroupOut:
    role = ctx.db.get(Role, row.role_id) if row.role_id else None
    members = ctx.db.scalar(select(func.count()).select_from(ScimGroupMember).where(ScimGroupMember.group_id == row.id))
    return GroupOut(id=row.id, name=row.display_name, members=members, role_id=row.role_id, role_name=role.name if role else None)


@manage.get("/groups", response_model=PageOut[GroupOut])
def groups(organization_id: str, page: Page, ctx: Manager):
    return paginate(ctx.db, select(ScimGroup).where(ScimGroup.organization_id == ctx.org_id), ScimGroup, page,
                    lambda g: _group_out(ctx, g))


@manage.put("/groups/{group_id}/role", response_model=GroupOut)
def map_group(organization_id: str, group_id: str, body: GroupRoleIn, ctx: Manager):
    owner_only(ctx, "scim")
    scim = Scim(ctx.db, ctx.org_id, actor_type="user", actor_id=ctx.principal.id, ip=ctx.ip)
    row = ctx.get(ScimGroup, group_id)
    old, row.role_id = row.role_id, starting_role(ctx, body.role_id) if body.role_id else None
    ctx.db.flush()
    ctx.audit("scim.group_mapped", "scim_group", row.id, old=old, new=row.role_id)
    scim.refresh_roles({m.id for m in scim.members(row)})
    return _group_out(ctx, row)


# ---------------------------------------------------------------- the protocol, for the identity provider
class ScimResponse(JSONResponse):
    media_type = "application/scim+json"


class ScimRoute(APIRoute):
    """Errors in the form that SCIM clients read."""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except AppError as e:
                # 402 means nothing to a SCIM client. The text says what is wrong.
                code, detail, kind = (403 if e.status == 402 else e.status), e.message, getattr(e, "scim_type", None)
            except RequestValidationError:
                code, detail, kind = 400, "The request is not valid.", "invalidSyntax"
            body = {"schemas": [ERROR_SCHEMA], "status": str(code), "detail": detail}
            return ScimResponse(body | ({"scimType": kind} if kind else {}), code,
                                headers={"WWW-Authenticate": "Bearer"} if code == 401 else None)

        return handler


protocol = APIRouter(prefix="/scim/v2", route_class=ScimRoute, default_response_class=ScimResponse, include_in_schema=False)


def _base() -> str:
    return get_settings().dashboard_url.rstrip("/") + "/api/v1/scim/v2"


def connect(request: Request) -> Iterator[Scim]:
    """The organisation comes from the token alone. IP rules do not apply: the provider's cloud calls from anywhere."""
    ip = client_ip(request)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    with system_session() as db:
        row = db.scalar(select(ScimToken).join(Organization, Organization.id == ScimToken.organization_id).where(
            ScimToken.token_hash == hash_token(token.strip()), ScimToken.revoked_at.is_(None),
            Organization.deleted_at.is_(None))) if scheme.lower() == "bearer" and token else None
        if row is None:
            rate_limit("scim-auth", ip, limit=60, window_seconds=300)
            raise Unauthenticated("The SCIM token is not valid.")
        rate_limit("scim", row.organization_id, limit=1500, window_seconds=60)
        row.last_used_at = now()
        yield Scim(db, row.organization_id, actor_type="scim", actor_id=row.id, ip=ip)


Client = Annotated[Scim, Depends(connect, scope="function")]
Document = Annotated[dict[str, Any], Body()]


def _meta(kind: str, row) -> dict[str, str]:
    return {"resourceType": kind, "created": row.created_at.isoformat(), "lastModified": row.updated_at.isoformat(),
            "location": f"{_base()}/{kind}s/{row.id}"}


def _user(s: Scim, row: ScimUser) -> dict[str, Any]:
    links = s.db.execute(select(ScimGroup.id, ScimGroup.display_name).join(
        ScimGroupMember, ScimGroupMember.group_id == ScimGroup.id).where(ScimGroupMember.scim_user_id == row.id)).all()
    out = {"schemas": [USER_SCHEMA], "id": row.id, "userName": row.user_name, "displayName": row.display_name,
           "name": {"formatted": row.display_name}, "active": row.active, "meta": _meta("User", row),
           "emails": [{"value": s.db.get(User, row.user_id).email, "type": "work", "primary": True}],
           "groups": [{"value": i, "display": name} for i, name in links]}
    return out | ({"externalId": row.external_id} if row.external_id else {})


def _group(s: Scim, row: ScimGroup, excluded: str = "") -> dict[str, Any]:
    out = {"schemas": [GROUP_SCHEMA], "id": row.id, "displayName": row.display_name, "meta": _meta("Group", row)}
    if row.external_id:
        out["externalId"] = row.external_id
    if "members" not in [x.strip().lower() for x in excluded.split(",")]:
        out["members"] = [{"value": m.id, "display": m.user_name, "$ref": f"{_base()}/Users/{m.id}"} for m in s.members(row)]
    return out


def _list(items: list[dict[str, Any]], total: int, start: int) -> dict[str, Any]:
    return {"schemas": [LIST_SCHEMA], "totalResults": total, "startIndex": start, "itemsPerPage": len(items), "Resources": items}


def _select(s: Scim, model: type, where, start: int, count: int):
    q = select(model).where(model.organization_id == s.org_id, *where)
    total = s.db.scalar(select(func.count()).select_from(q.subquery()))
    start, count = max(1, start), max(0, min(200, count))  # RFC 7644 3.4.2.4: out of range is corrected, not refused
    return s.db.scalars(q.order_by(model.id).offset(start - 1).limit(count)).all(), total, start


@protocol.get("/Users")
def list_users(s: Client, filter: Annotated[str | None, Query(max_length=600)] = None, startIndex: int = 1, count: int = 100):
    where = []
    if found := parse_filter(filter, ("userName", "externalId")):
        name, value = found
        where = [ScimUser.user_name == value.lower() if name == "userName" else ScimUser.external_id == value]
    rows, total, start = _select(s, ScimUser, where, startIndex, count)
    return _list([_user(s, r) for r in rows], total, start)


@protocol.post("/Users", status_code=201)
def create_user(body: Document, s: Client):
    return _user(s, s.create_user(body))


@protocol.get("/Users/{id_}")
def get_user(id_: str, s: Client):
    return _user(s, s.own(ScimUser, id_))


@protocol.put("/Users/{id_}")
def replace_user(id_: str, body: Document, s: Client):
    row = s.own(ScimUser, id_)
    s.set_user(row, body={"externalId": None} | body)
    return _user(s, row)


@protocol.patch("/Users/{id_}")
def patch_user(id_: str, body: Document, s: Client):
    row = s.own(ScimUser, id_)
    s.patch_user(row, body)
    return _user(s, row)


@protocol.delete("/Users/{id_}", status_code=204, response_class=Response)
def delete_user(id_: str, s: Client):
    s.delete_user(s.own(ScimUser, id_))


@protocol.get("/Groups")
def list_groups(s: Client, filter: Annotated[str | None, Query(max_length=600)] = None, startIndex: int = 1, count: int = 100,
                excludedAttributes: str = ""):
    where = []
    if found := parse_filter(filter, ("displayName", "externalId")):
        name, value = found
        where = [(ScimGroup.display_name if name == "displayName" else ScimGroup.external_id) == value]
    rows, total, start = _select(s, ScimGroup, where, startIndex, count)
    return _list([_group(s, r, excludedAttributes) for r in rows], total, start)


@protocol.post("/Groups", status_code=201)
def create_group(body: Document, s: Client):
    return _group(s, s.create_group(body))


@protocol.get("/Groups/{id_}")
def get_group(id_: str, s: Client, excludedAttributes: str = ""):
    return _group(s, s.own(ScimGroup, id_), excludedAttributes)


@protocol.put("/Groups/{id_}")
def replace_group(id_: str, body: Document, s: Client):
    row = s.own(ScimGroup, id_)
    s.update_group(row, {"externalId": None, "members": []} | body)
    return _group(s, row)


@protocol.patch("/Groups/{id_}")
def patch_group(id_: str, body: Document, s: Client):
    row = s.own(ScimGroup, id_)
    s.patch_group(row, body)
    return _group(s, row)


@protocol.delete("/Groups/{id_}", status_code=204, response_class=Response)
def delete_group(id_: str, s: Client):
    s.delete_group(s.own(ScimGroup, id_))


@protocol.get("/ServiceProviderConfig")
def provider_config(s: Client):
    no = {"supported": False}
    return {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"], "patch": {"supported": True},
            "bulk": no | {"maxOperations": 0, "maxPayloadSize": 0}, "filter": {"supported": True, "maxResults": 200},
            "changePassword": no, "sort": no, "etag": no,
            "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token", "primary": True,
                                       "description": "A token that an owner creates in OmniQA"}]}


_TYPES = {"User": ("/Users", USER_SCHEMA), "Group": ("/Groups", GROUP_SCHEMA)}


def _attribute(name: str, type_: str = "string", *, required: bool = False, many: bool = False, readonly: bool = False,
               unique: bool = False, sub: list[dict] | None = None) -> dict[str, Any]:
    out = {"name": name, "type": type_, "multiValued": many, "required": required, "caseExact": False,
           "description": "", "mutability": "readOnly" if readonly else "readWrite", "returned": "default",
           "uniqueness": "server" if unique else "none"}
    return out | ({"subAttributes": sub} if sub else {})


_SCHEMAS = {
    USER_SCHEMA: ("User", [
        _attribute("userName", required=True, unique=True), _attribute("displayName"), _attribute("active", "boolean"),
        _attribute("name", "complex", sub=[_attribute("formatted"), _attribute("givenName"), _attribute("familyName")]),
        _attribute("emails", "complex", many=True, sub=[_attribute("value"), _attribute("type"), _attribute("primary", "boolean")]),
        _attribute("groups", "complex", many=True, readonly=True, sub=[_attribute("value"), _attribute("display")])]),
    GROUP_SCHEMA: ("Group", [
        _attribute("displayName", required=True, unique=True),
        _attribute("members", "complex", many=True, sub=[_attribute("value"), _attribute("display"), _attribute("$ref", "reference")])]),
}


def _resource_type(name: str) -> dict[str, Any]:
    endpoint, schema = _TYPES[name]
    return {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": name, "name": name, "endpoint": endpoint,
            "schema": schema, "meta": {"resourceType": "ResourceType", "location": f"{_base()}/ResourceTypes/{name}"}}


def _schema(urn: str) -> dict[str, Any]:
    name, attributes = _SCHEMAS[urn]
    return {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:Schema"], "id": urn, "name": name, "attributes": attributes,
            "meta": {"resourceType": "Schema", "location": f"{_base()}/Schemas/{urn}"}}


@protocol.get("/ResourceTypes")
def resource_types(s: Client):
    return _list([_resource_type(n) for n in _TYPES], len(_TYPES), 1)


@protocol.get("/Schemas")
def schemas(s: Client):
    return _list([_schema(u) for u in _SCHEMAS], len(_SCHEMAS), 1)


router = APIRouter()
router.include_router(manage)
router.include_router(protocol)
