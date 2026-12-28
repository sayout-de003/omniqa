from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

FactKind = Literal["purpose", "role", "workflow", "dependency", "goal"]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=5000)]


class Fact(BaseModel):
    key: str
    kind: str
    text: str
    provenance: str
    basis: list[str] = []
    rejected: bool = Field(False, description="A person said that this is wrong. It is kept, so that it does not come back")


class ModelOut(BaseModel):
    project_id: str
    domain: str
    domain_name: str
    domain_confidence: str
    domain_provenance: str
    purpose: str
    facts: list[Fact]
    risks: list[dict[str, Any]] = Field(description="What often goes wrong in applications of this kind")
    known_domains: dict[str, str]
    commit_sha: str | None
    updated_at: datetime | None


class ModelPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str | None = Field(None, max_length=40, description="null gives the decision back to the recognition")
    purpose: str | None = Field(None, max_length=5000, description="null gives the text back to the analysis")


class FactIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["role", "workflow", "dependency", "goal"]
    text: Text


class FactPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Text


AnnotationKind = Literal["intended", "risk", "note"]


class AnnotationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: AnnotationKind
    text: Text
    finding_id: str | None = None
    feature_id: str | None = None


class AnnotationPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: AnnotationKind | None = None
    text: Text | None = None


class ProjectAnnotation(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    kind: str
    text: str
    finding_id: str | None
    feature_id: str | None
    mission_id: str | None
    author_id: str | None
    created_at: datetime
    updated_at: datetime
