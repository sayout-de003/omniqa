"""What an AI agent asks the people of a project. A question is asked once: asking it again returns the answer."""

import hashlib
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Response
from omniqa_contracts.quality import StatementRule
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select

from ...core.context import Ctx, require
from ...core.errors import Conflict, NotFound
from ...core.pagination import Page, PageOut, paginate
from ...db.models import BusinessRule, Feature, Project, ProjectQuestion
from ..business_rules import service as rules

router = APIRouter()
MOST_OPEN = 20  # more than anybody answers
Reader = Annotated[Ctx, Depends(require("projects:read"))]
# As for confirming a rule: the answer decides what is right. The key of an agent does not have this permission.
Decider = Annotated[Ctx, Depends(require("scenarios:approve"))]


def _text(most: int):
    return Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=most)]


class QuestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: _text(1000)
    why: str = Field("", max_length=2000, description="What depends on the answer")
    options: list[_text(200)] = Field([], max_length=6, description="Likely answers")
    feature_id: str | None = None


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answer: _text(4000)
    rule: str = Field("", max_length=2000, description="Also save this sentence as a confirmed rule of the project")


class QuestionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    feature_id: str | None
    rule_id: str | None
    text: str
    why: str
    options: list[str]
    status: str
    answer: str
    decided_by: str | None
    created_at: datetime
    updated_at: datetime


@router.get("/projects/{project_id}/questions", response_model=PageOut[QuestionOut])
def list_questions(project_id: str, page: Page, ctx: Reader, status: Literal["open", "answered", "skipped"] | None = None):
    project, Q = ctx.get(Project, project_id), ProjectQuestion
    stmt = select(Q).where(Q.project_id == project.id)
    if status:
        stmt = stmt.where(Q.status == status)
    return paginate(ctx.db, stmt, Q, page, QuestionOut.model_validate)


@router.post("/projects/{project_id}/questions", status_code=201)
def ask(project_id: str, body: QuestionIn, ctx: Annotated[Ctx, Depends(require("scenarios:write"))], response: Response) -> QuestionOut:
    project, Q = ctx.get(Project, project_id), ProjectQuestion
    if body.feature_id and ctx.get(Feature, body.feature_id).project_id != project.id:
        raise NotFound("Feature not found")
    key = hashlib.sha256(" ".join(body.text.lower().split()).encode()).hexdigest()
    if known := ctx.db.scalar(select(Q).where(Q.project_id == project.id, Q.key == key)):
        response.status_code = 200
        return QuestionOut.model_validate(known)
    if ctx.db.scalar(select(func.count()).select_from(Q).where(Q.project_id == project.id, Q.status == "open")) >= MOST_OPEN:
        raise Conflict("Many questions wait for an answer already. Go on with a stated assumption.", code="too_many_questions")
    q = Q(organization_id=ctx.org_id, project_id=project.id, key=key, **body.model_dump())
    ctx.db.add(q)
    ctx.db.flush()
    ctx.audit("question.ask", "question", q.id, project_id=project.id, text=q.text)
    return QuestionOut.model_validate(q)


@router.post("/questions/{question_id}/answer")
def answer(question_id: str, body: AnswerIn, ctx: Decider) -> QuestionOut:
    q = ctx.get(ProjectQuestion, question_id)
    if sentence := body.rule.strip():
        r = _rule(ctx, q, sentence)
        q.rule_id = r.id
    q.status, q.answer, q.decided_by = "answered", body.answer, ctx.principal.user_id
    ctx.db.flush()
    ctx.audit("question.answer", "question", q.id, project_id=q.project_id, answer=q.answer, rule_id=q.rule_id)
    return QuestionOut.model_validate(q)


def _rule(ctx: Ctx, q: ProjectQuestion, sentence: str) -> BusinessRule:
    """The person vouches for this sentence, also when it was proposed or rejected before."""
    known = ctx.db.scalars(select(BusinessRule).where(
        BusinessRule.project_id == q.project_id, BusinessRule.kind == "statement", func.lower(BusinessRule.statement) == sentence.lower())
        .order_by(BusinessRule.id)).first()
    if known:
        rules.confirm(ctx.db, known, ctx.principal.user_id)
        return known
    return rules.create(ctx.db, organization_id=ctx.org_id, project_id=q.project_id, definition=StatementRule(), statement=sentence,
                        feature_id=q.feature_id, user_id=ctx.principal.user_id)


@router.post("/questions/{question_id}/skip")
def skip(question_id: str, ctx: Decider) -> QuestionOut:
    q = ctx.get(ProjectQuestion, question_id)
    if q.status != "open":
        raise Conflict("This question is closed already")
    q.status, q.decided_by = "skipped", ctx.principal.user_id
    ctx.db.flush()
    ctx.audit("question.skip", "question", q.id, project_id=q.project_id)
    return QuestionOut.model_validate(q)
