from datetime import datetime
from typing import Annotated, Any, Literal

from omniqa_contracts.quality import Persona
from pydantic import BaseModel, ConfigDict, Field

Strategy = Literal["goal", "unusual_path", "persona", "adversarial", "cross_feature", "regression"]


class MissionConfig(BaseModel):
    """The part of a run's configuration that a mission may set."""

    model_config = ConfigDict(extra="forbid")
    changed_files: list[str] = Field([], max_length=5000)
    max_parallel: int | None = Field(None, ge=1, le=20)
    allow_destructive: bool | None = None
    allow_security_active: bool | None = None
    skip_repository: bool = False
    record_video: bool = False
    use_llm: bool = True
    application_version: str | None = Field(None, max_length=120)


class MissionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment_id: str
    objective: str = Field("", max_length=2000, description="In plain words. May be empty with a ready-made objective")
    preset: str | None = Field(None, max_length=40, description="Key of a ready-made objective")
    mode: Literal["autonomous", "guided"] = Field("autonomous", description="guided: ideas that people add go first in the next round")
    strategies: list[Strategy] = Field([], max_length=6, description="Empty = those of the ready-made objective, else all")
    personas: list[Persona] = Field([], max_length=10, description="Empty = chosen from the objective")
    feature_ids: list[str] = Field([], max_length=50, description="Empty = found from the words of the objective")
    max_rounds: int = Field(5, ge=1, le=20)
    max_scenarios: int = Field(40, ge=1, le=200)
    repository_id: str | None = None
    commit_sha: str | None = Field(None, pattern=r"^[0-9a-fA-F]{7,64}$")
    branch: str | None = Field(None, max_length=200)
    config: MissionConfig = MissionConfig()


class MissionOut(BaseModel):
    id: str
    project_id: str
    environment_id: str
    run_id: str | None
    run_status: str | None
    needs_approval: bool
    approval_reasons: list[str]
    objective: str
    mode: str
    strategies: list[str]
    personas: list[str]
    feature_ids: list[str]
    max_rounds: int
    max_scenarios: int
    status: str
    stop_reason: str
    outcomes: dict[str, int] = Field(description="How many ideas were held, refuted, blocked, open or not_run")
    created_by: str | None
    created_at: datetime


class HypothesisOut(BaseModel):
    id: str
    round: int = Field(description="0 = waiting for a round")
    text: str
    basis: str
    technique: str
    subject: str
    author: str
    scenario_id: str | None
    execution_id: str | None
    priority: float
    outcome: str = Field(description="open | held | refuted | blocked | not_run")
    explanation: str
    finding_id: str | None
    created_at: datetime


class ScopeFeature(BaseModel):
    id: str
    name: str
    reason: str


class ScopeOut(BaseModel):
    features: list[ScopeFeature] = []
    explanation: str = ""
    fallback: bool = Field(False, description="The objective named nothing that is known, so the work goes in the order of risk")


class AnnotationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["intended", "risk", "note"] = Field("note", description="risk: raises the priority of the feature")
    text: Annotated[str, Field(min_length=1, max_length=4000, pattern=r"\S")]
    feature_id: str | None = None
    finding_id: str | None = None


class AnnotationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    kind: str
    text: str
    feature_id: str | None
    finding_id: str | None
    author_id: str | None
    created_at: datetime


class HypothesisIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, Field(min_length=3, max_length=1000, pattern=r"\S")] = Field(
        description="What to try or what may be wrong, in plain words")
    feature_id: str | None = Field(None, description="Helps to find the right screen")


class MissionDetail(MissionOut):
    scope: ScopeOut
    hypotheses: list[HypothesisOut]
    annotations: list[AnnotationOut]
    coverage: dict[str, Any] = Field(description="pages, controls, rules, transitions and workflows: total, tried and not_tried")
    rounds: dict[str, Any] = Field(description="Per round: how many ideas were considered and why others were left out")


class PresetOut(BaseModel):
    key: str
    title: str
    objective: str
    description: str
    strategies: list[str]
    personas: list[str]
    needs_feature: bool
