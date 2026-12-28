from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Place(BaseModel):
    route: str
    role: str
    viewport: str


class Element(BaseModel):
    route: str
    viewport: str
    ref: str
    name: str
    box: list[float] = Field(description="x, y, width and height in CSS pixels, measured on the whole page")
    screenshot_evidence_id: str | None = None


class UxItem(BaseModel):
    finding_id: str
    title: str
    detail: str
    why: str = Field(description="What it means for the person who uses the application")
    suggestion: str
    criterion: str
    classification: str
    severity: str
    confidence: str
    evidence_level: str = Field(description="ai_interpretation: a model said it. It is never proof")
    status: str
    measured: list[str]
    screens: list[Place]
    elements: list[Element]
    evidence_ids: list[str]


class Answer(BaseModel):
    question: Literal["goal", "notice", "understand", "progress"]
    answer: Literal["yes", "no", "unknown"]
    basis: str
    by: Literal["measurement", "model"]
    evidence_id: str | None


class WalkStep(BaseModel):
    screen: str
    action: str
    answers: list[Answer]


class WalkthroughOut(BaseModel):
    id: str
    run_id: str | None
    key: str
    goal: str
    persona: str
    author: str = Field(description="llm: a model answered some of the questions. Each answer says which")
    steps: list[WalkStep]
    updated_at: datetime


class NotReviewed(BaseModel):
    what: str
    reason: str


class Suppressed(BaseModel):
    rule: str
    title: str


class UxOverview(BaseModel):
    run_id: str | None = Field(description="None: no run has looked at the screens yet")
    pages: int
    screens: int
    model: str = Field(description="used, reused, failed, no_pictures, no_vision, no_model, off or not_needed")
    concerns: list[UxItem]
    improvements: list[UxItem]
    defects: list[UxItem] = Field(description="Objectively broken. They are in the list of defects as well")
    walkthroughs: list[WalkthroughOut]
    not_reviewed: list[NotReviewed]
    more_not_reviewed: int
    suppressed: list[Suppressed] = Field(description="Found and left out, because a run reports only the most important ones")
