from datetime import datetime
from typing import Any, Literal

from omniqa_contracts.quality import RuleDefinition
from pydantic import BaseModel, ConfigDict, Field

Kind = Literal["limit", "transitions", "unique", "formula", "ownership", "idempotent", "permission", "required", "statement"]
Status = Literal["proposed", "confirmed", "rejected", "outdated"]


class RuleCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: RuleDefinition
    statement: str = Field("", max_length=2000, description="One plain sentence. Written from the definition when empty")
    feature_id: str | None = None


class RulePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    definition: RuleDefinition | None = None
    statement: str | None = Field(None, min_length=1, max_length=2000)
    feature_id: str | None = None


class RuleOut(BaseModel):
    id: str
    key: str
    kind: str
    statement: str
    definition: dict[str, Any]
    feature_id: str | None
    provenance: str
    status: str
    confidence: str
    source_refs: list[Any]
    commit_sha: str | None
    conflicts: list[str] = Field(description="Rules that contradict this one and are not yet settled")
    disputed_by: list[str] = Field(description="Unsettled rules that contradict this one")
    decided_by: str | None
    last_checked_run_id: str | None
    last_result: str
    created_at: datetime
    updated_at: datetime
