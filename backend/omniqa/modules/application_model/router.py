from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import select

from ...core.context import Ctx, require
from ...core.errors import NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import Annotation, ApplicationModel, Feature, Finding, Project
from . import service
from .recognition import domains
from .schemas import (
    AnnotationIn,
    AnnotationKind,
    AnnotationPatch,
    Fact,
    FactIn,
    FactPatch,
    ModelOut,
    ModelPatch,
    ProjectAnnotation,
)

router = APIRouter()
Reader = Annotated[Ctx, Depends(require("projects:read"))]
Writer = Annotated[Ctx, Depends(require("scenarios:write"))]


def _out(row: ApplicationModel) -> ModelOut:
    d = service.known_domain(row)
    names = {k: x.name for k, x in domains().items()}
    return ModelOut(
        project_id=row.project_id, domain=row.domain, domain_name=names.get(row.domain, ""), domain_confidence=row.domain_confidence,
        domain_provenance=row.domain_provenance, purpose=row.purpose, facts=[Fact.model_validate(f) for f in row.facts],
        risks=[r.model_dump(mode="json") for r in d.risks] if d else [], known_domains=names, commit_sha=row.commit_sha, updated_at=row.updated_at)


@router.get("/projects/{project_id}/application-model")
def get_application_model(project_id: str, ctx: Reader) -> ModelOut:
    return _out(service.get(ctx.db, ctx.get(Project, project_id).id))


@router.patch("/projects/{project_id}/application-model")
def correct_application_model(project_id: str, body: ModelPatch, ctx: Writer) -> ModelOut:
    project = ctx.get(Project, project_id)
    changes = body.model_dump(include=body.model_fields_set)
    row = service.correct(ctx.db, project.id, changes)
    ctx.audit("application_model.correct", "project", project.id, **changes)
    return _out(row)


@router.post("/projects/{project_id}/application-model/facts", status_code=201)
def add_fact(project_id: str, body: FactIn, ctx: Writer) -> ModelOut:
    project = ctx.get(Project, project_id)
    row = service.add_fact(ctx.db, project.id, body.kind, body.text)
    ctx.audit("application_model.fact_add", "project", project.id, kind=body.kind, text=body.text)
    return _out(row)


# Keys hold paths and rule keys, so they may contain slashes.
@router.patch("/projects/{project_id}/application-model/facts/{fact_key:path}")
def edit_fact(project_id: str, fact_key: str, body: FactPatch, ctx: Writer) -> ModelOut:
    project = ctx.get(Project, project_id)
    row = service.edit_fact(ctx.db, project.id, fact_key, body.text)
    ctx.audit("application_model.fact_edit", "project", project.id, fact=fact_key, text=body.text)
    return _out(row)


@router.delete("/projects/{project_id}/application-model/facts/{fact_key:path}")
def refuse_fact(project_id: str, fact_key: str, ctx: Writer) -> ModelOut:
    project = ctx.get(Project, project_id)
    row = service.refuse_fact(ctx.db, project.id, fact_key)
    ctx.audit("application_model.fact_refuse", "project", project.id, fact=fact_key)
    return _out(row)


# ---------------------------------------------------------------- annotations
def _may_write(ctx: Ctx, finding_id: str | None) -> None:
    ctx.need("findings:write" if finding_id else "scenarios:write")


@router.get("/projects/{project_id}/annotations", response_model=PageOut[ProjectAnnotation])
def list_annotations(project_id: str, page: Page, ctx: Reader, kind: AnnotationKind | None = None, finding_id: str | None = None,
                     feature_id: str | None = None):
    project, A = ctx.get(Project, project_id), Annotation
    stmt = select(A).where(A.project_id == project.id)
    for column, value in ((A.kind, kind), (A.finding_id, finding_id), (A.feature_id, feature_id)):
        if value is not None:
            stmt = stmt.where(column == value)
    return paginate(ctx.db, stmt, A, page, ProjectAnnotation.model_validate)


@router.post("/projects/{project_id}/annotations", status_code=201)
def add_annotation(project_id: str, body: AnnotationIn, ctx: Reader) -> ProjectAnnotation:
    """`intended` on a finding says that the behaviour is right. The next verification of that finding takes it into account."""
    project = ctx.get(Project, project_id)
    _may_write(ctx, body.finding_id)
    for model, id_ in ((Finding, body.finding_id), (Feature, body.feature_id)):
        if id_ and ctx.get(model, id_).project_id != project.id:
            raise NotFound(f"{model.__name__} not found")
    a = Annotation(organization_id=ctx.org_id, project_id=project.id, kind=body.kind, text=body.text, finding_id=body.finding_id,
                   feature_id=body.feature_id, author_id=ctx.principal.user_id)
    ctx.db.add(a)
    ctx.db.flush()
    ctx.audit("annotation.create", "annotation", a.id, project_id=project.id, kind=a.kind, finding_id=a.finding_id, feature_id=a.feature_id)
    return ProjectAnnotation.model_validate(a)


def _annotation(ctx: Ctx, project_id: str, annotation_id: str) -> Annotation:
    project, a = ctx.get(Project, project_id), ctx.get(Annotation, annotation_id)
    if a.project_id != project.id:
        raise NotFound("Annotation not found")
    _may_write(ctx, a.finding_id)
    return a


@router.patch("/projects/{project_id}/annotations/{annotation_id}")
def edit_annotation(project_id: str, annotation_id: str, body: AnnotationPatch, ctx: Reader) -> ProjectAnnotation:
    a = _annotation(ctx, project_id, annotation_id)
    a.kind, a.text = body.kind or a.kind, body.text or a.text
    a.author_id = ctx.principal.user_id
    ctx.db.flush()
    ctx.audit("annotation.update", "annotation", a.id, project_id=a.project_id, kind=a.kind)
    return ProjectAnnotation.model_validate(a)


@router.delete("/projects/{project_id}/annotations/{annotation_id}", status_code=204)
def delete_annotation(project_id: str, annotation_id: str, ctx: Reader):
    a = _annotation(ctx, project_id, annotation_id)
    ctx.audit("annotation.delete", "annotation", a.id, project_id=a.project_id, kind=a.kind, text=a.text)
    ctx.db.delete(a)
