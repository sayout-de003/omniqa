from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from omniqa_contracts.quality import Provenance
from sqlalchemy import func, select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import BusinessRule, Feature, Project
from . import service
from .schemas import Kind, RuleCreate, RuleOut, RulePatch, RuleProposal, Status

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
Writer = Annotated[Ctx, Depends(require("scenarios:write"))]
Approver = Annotated[Ctx, Depends(require("scenarios:approve"))]


def _out(r: BusinessRule, disputes: dict[str, list[str]]) -> RuleOut:
    return RuleOut(**{k: getattr(r, k) for k in RuleOut.model_fields if k != "disputed_by"}, disputed_by=disputes.get(r.id, []))


def _rule(ctx: Ctx, project_id: str, rule_id: str) -> BusinessRule:
    project, r = ctx.get(Project, project_id), ctx.get(BusinessRule, rule_id)
    if r.project_id != project.id:
        raise NotFound("BusinessRule not found")
    return r


def _answer(ctx: Ctx, r: BusinessRule) -> RuleOut:
    ctx.db.flush()
    return _out(r, service.disputes(ctx.db, r.project_id))


@router.get("/projects/{project_id}/rules", response_model=PageOut[RuleOut])
def list_rules(project_id: str, page: Page, ctx: Reader, kind: Kind | None = None, status: Status | None = None, provenance: Provenance | None = None,
               feature_id: str | None = None, conflicting: bool | None = None,
               result: Annotated[str | None, Query(pattern="^(not_tested|held|violated|blocked)$")] = None,
               q: Annotated[str | None, Query(max_length=200)] = None):
    project = ctx.get(Project, project_id)
    B = BusinessRule
    stmt = select(B).where(B.project_id == project.id)
    for column, value in ((B.kind, kind), (B.status, status), (B.provenance, provenance), (B.feature_id, feature_id), (B.last_result, result)):
        if value is not None:
            stmt = stmt.where(column == value)
    if conflicting is not None:
        stmt = stmt.where((func.cardinality(B.conflicts) > 0) == conflicting)
    if q:
        stmt = stmt.where(B.statement.icontains(q, autoescape=True))
    disputes = service.disputes(ctx.db, project.id)
    return paginate(ctx.db, stmt, B, page, lambda r: _out(r, disputes))


@router.post("/projects/{project_id}/rules", status_code=201)
def create_rule(project_id: str, body: RuleCreate, ctx: Writer) -> RuleOut:
    project = ctx.get(Project, project_id)
    r = service.create(ctx.db, organization_id=ctx.org_id, project_id=project.id, definition=body.definition, statement=body.statement,
                       feature_id=body.feature_id, user_id=ctx.principal.user_id)
    ctx.audit("rule.create", "business_rule", r.id, project_id=project.id, kind=r.kind, statement=r.statement)
    return _answer(ctx, r)


@router.post("/projects/{project_id}/rules/proposals", status_code=201)
def propose_rule(project_id: str, body: RuleProposal, ctx: Writer, response: Response) -> RuleOut:
    """For AI agents. The rule is an assumption until a person confirms it. A rule that is known already is returned with status 200."""
    project = ctx.get(Project, project_id)
    r, new = service.propose(ctx.db, organization_id=ctx.org_id, project_id=project.id, definition=body.definition, statement=body.statement,
                             feature_id=body.feature_id, basis=body.basis, confidence=body.confidence,
                             places=[p.model_dump(mode="json") for p in body.source_refs])
    if new:
        ctx.audit("rule.propose", "business_rule", r.id, project_id=project.id, kind=r.kind, statement=r.statement)
    else:
        response.status_code = 200
    return _answer(ctx, r)


@router.get("/projects/{project_id}/rules/{rule_id}")
def get_rule(project_id: str, rule_id: str, ctx: Reader) -> RuleOut:
    return _answer(ctx, _rule(ctx, project_id, rule_id))


@router.patch("/projects/{project_id}/rules/{rule_id}")
def edit_rule(project_id: str, rule_id: str, body: RulePatch, ctx: Writer) -> RuleOut:
    """A new definition or statement makes the rule the person's own. The feature alone is only a link."""
    r = _rule(ctx, project_id, rule_id)
    if service.decided(r) and (body.definition is not None or body.statement is not None):
        ctx.need("scenarios:approve")  # it replaces a decision
    before = r.statement
    if "feature_id" in body.model_fields_set:
        if body.feature_id and ctx.get(Feature, body.feature_id).project_id != r.project_id:
            raise NotFound("Feature not found")
        r.feature_id = body.feature_id
    if body.definition is not None or body.statement is not None:
        service.edit(ctx.db, r, definition=body.definition, statement=body.statement, user_id=ctx.principal.user_id)
    ctx.audit("rule.update", "business_rule", r.id, project_id=r.project_id, before=before, statement=r.statement)
    return _answer(ctx, r)


@router.post("/projects/{project_id}/rules/{rule_id}/confirm")
def confirm_rule(project_id: str, rule_id: str, ctx: Approver) -> RuleOut:
    r = _rule(ctx, project_id, rule_id)
    origin = r.provenance
    service.confirm(ctx.db, r, ctx.principal.user_id)
    ctx.audit("rule.confirm", "business_rule", r.id, project_id=r.project_id, origin=origin, statement=r.statement)
    return _answer(ctx, r)


@router.post("/projects/{project_id}/rules/{rule_id}/reject")
def reject_rule(project_id: str, rule_id: str, ctx: Approver) -> RuleOut:
    r = _rule(ctx, project_id, rule_id)
    service.reject(ctx.db, r, ctx.principal.user_id)
    ctx.audit("rule.reject", "business_rule", r.id, project_id=r.project_id, statement=r.statement)
    return _answer(ctx, r)


@router.delete("/projects/{project_id}/rules/{rule_id}", status_code=204)
def delete_rule(project_id: str, rule_id: str, ctx: Writer):
    r = _rule(ctx, project_id, rule_id)
    if service.decided(r):
        ctx.need("scenarios:approve")  # as for editing: it removes a decision
    ctx.audit("rule.delete", "business_rule", r.id, project_id=r.project_id, statement=r.statement)
    service.delete(ctx.db, r)
