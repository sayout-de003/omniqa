from datetime import datetime
from typing import Annotated, Any, Literal

from omniqa_contracts.scenario import Step
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .generators import Generate

Kind = Literal["dataset", "template", "persona", "setup", "teardown"]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,59}$")]
FieldName = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_-]{0,59}$")]
Scalar = str | int | float | bool | None


class Generated(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generate: Generate


Fields = Annotated[dict[FieldName, Generated | Scalar], Field(min_length=1, max_length=50)]


class Content(BaseModel):
    """dataset: rows. template: fields and count. persona: fields. setup and teardown: steps."""

    model_config = ConfigDict(extra="forbid")
    rows: list[Fields] = Field([], max_length=200)
    fields: Fields | None = None
    count: int = Field(1, ge=1, le=200)
    steps: list[Step] = Field([], max_length=30)


class DatasetBody(BaseModel):
    content: Content
    seed: int = Field(1, ge=0, le=2**31 - 1, description="The same seed gives the same values")


class DatasetCreate(DatasetBody):
    kind: Kind
    name: Name
    description: str = Field("", max_length=1000)
    role: str | None = Field(None, pattern=r"^[a-z0-9][a-z0-9_-]{0,59}$", description="Personas: the role of the person, or guest")

    @model_validator(mode="after")
    def _role(self):
        if (self.kind == "persona") != bool(self.role):
            raise ValueError("a persona needs a role" if self.kind == "persona" else "only a persona has a role")
        if self.name == "persona":
            raise ValueError("the name 'persona' is reserved: {{data.persona.FIELD}} is the persona of the scenario's role")
        return self


class NewVersion(DatasetBody):
    expected_version: int | None = Field(None, description="Rejects the edit if someone else has saved a newer version")
    description: str | None = Field(None, max_length=1000)


class Preview(DatasetBody):
    kind: Kind
    name: Name = "preview"


class PreviewOut(BaseModel):
    rows: list[dict[str, Any]]


class DatasetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_id: str
    kind: Kind
    name: str
    description: str
    role: str | None
    current_version: int
    created_at: datetime
    updated_at: datetime


class UsedBy(BaseModel):
    id: str
    title: str


class DatasetDetail(DatasetOut):
    content: Content
    seed: int
    rows: list[dict[str, Any]] = Field(description="The values that scenarios get")
    used_by: list[UsedBy]


class VersionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    version: int
    content: Content
    seed: int
    author: str
    created_at: datetime


class ApplySteps(BaseModel):
    dataset_id: str = Field(description="Of kind setup or teardown")
    expected_version: int | None = Field(None, description="Of the scenario")


class AppliedOut(BaseModel):
    scenario_id: str
    version: int
    state: str
    replaced: bool = Field(description="An earlier version of the same steps was replaced")


class ResetHookIn(BaseModel):
    url: str = Field(min_length=1, max_length=2000, description="A path of the application, or a URL on an allowed host")
    method: Literal["POST", "PUT", "DELETE"] = "POST"
    body: dict[str, Any] | None = None
    auth_role: str | None = Field(None, max_length=60, description="Test account that signs the call in")


class ResetHookOut(BaseModel):
    url: str
    method: str
    body: dict[str, Any] | None
    auth_role: str | None
    approved_by: str | None
    approved_at: datetime | None
    last_job_id: str | None
    last_status: str | None = Field(description="running | passed | failed | blocked, or null when it never ran")
    last_detail: str
