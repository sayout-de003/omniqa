"""The checker: an AI agent that did not write a finding tries to prove it wrong.

A review is stored beside the automatic checks. It changes neither the verdict nor the status, and it does not decide what counts.
"""

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from omniqa_contracts.discovery import SourceRef
from omniqa_contracts.enums import Confidence
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ...db.models import Finding

MOST = 5  # the newest are kept
Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class CodePlace(SourceRef):
    path: str = Field(min_length=1, max_length=500)
    line_start: int = Field(1, ge=1)
    symbol: str | None = Field(None, max_length=300)
    excerpt: str | None = Field(None, max_length=4000)


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    leaning: Literal["defect", "not_a_defect", "unclear"]
    reason: str = Field(min_length=10, max_length=4000, description="What settles it, in plain words")
    tried: list[Line] = Field(min_length=1, max_length=20, description="Each thing that was done to prove the finding wrong, and what came out")
    confidence: Confidence
    cause: str = Field("", max_length=4000, description="Why the application does this")
    source_refs: list[CodePlace] = Field([], max_length=10, description="The lines that cause it. Only lines that were read")


def add(f: Finding, body: ReviewIn) -> None:
    old = f.verification or {}
    new: dict[str, Any] = {**body.model_dump(mode="json"), "run_id": f.last_run_id, "at": datetime.now(UTC).isoformat()}
    f.verification = {**old, "reviews": [new, *old.get("reviews", [])][:MOST]}


def leaning(f: Finding) -> str:
    """Empty when nobody reviewed it, or when it was seen again in a newer run since."""
    newest = next(iter((f.verification or {}).get("reviews", [])), None)
    return newest["leaning"] if newest and newest["run_id"] == f.last_run_id else ""
