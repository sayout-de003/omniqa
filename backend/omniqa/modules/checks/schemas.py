from datetime import datetime
from typing import Annotated, Any, Literal

from omniqa_contracts.protocol import LoadLimits, LoadRequest
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Check = Literal["database", "load", "rules", "dependencies"]
NAMES: dict[str, tuple[str, str]] = {
    "database": ("Database check", "Reads the database and looks for orphaned rows, duplicates, unexpected nulls and "
                 "differences from the models in your code. It never writes."),
    "load": ("Load test", "Sends many requests to the application and measures speed and errors. Needs an approval for "
             "the environment."),
    "rules": ("Code rules", "Looks for risky code patterns in the repository. Matches are possible problems, not proof."),
    "dependencies": ("Vulnerable packages", "Compares package versions with the public OSV database. It sends the names "
                     "and versions of your packages to api.osv.dev, a service run by Google, so it is off until you "
                     "allow that."),
}


class Thresholds(BaseModel):
    """Leave a field out to measure without judging."""

    model_config = ConfigDict(extra="forbid")
    p95_ms: float | None = Field(None, gt=0, le=600_000, description="95% of requests must finish within this time")
    error_rate: float | None = Field(None, ge=0, le=1, description="0.01 = at most 1% failed requests")
    min_rps: float | None = Field(None, gt=0, le=2000, description="Requests per second to reach")


class LoadSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile: Literal["smoke", "baseline", "load", "stress", "spike", "soak", "recovery"] = "smoke"
    requests: list[LoadRequest] = Field(
        [LoadRequest(path="/")], min_length=1, max_length=20,
        description="Paths on the environment's address. Do not put real passwords or personal data in a body")
    role: str | None = Field(None, max_length=60, description="Sign in with this test account first")
    users: int = Field(1, ge=1, le=1000, description="Users at the same time, at the peak of the profile")
    seconds: int = Field(30, ge=5, le=3600)
    thresholds: Thresholds = Thresholds()

    @field_validator("requests")
    @classmethod
    def _paths(cls, v: list[LoadRequest]) -> list[LoadRequest]:
        for r in v:
            if not r.path.startswith("/") or r.path.startswith(("//", "/\\")) or len(r.path) > 2000:
                raise ValueError("Use a path that starts with one slash, such as /products")
        return v


class ChecksIn(BaseModel):
    """Only the fields that are sent change."""

    model_config = ConfigDict(extra="forbid")
    enabled: list[Check] | None = Field(None, description="Checks that full and regression runs include")
    share_dependencies: bool | None = Field(
        None, description="Allow OmniQA to send the names and versions of this project's public packages to api.osv.dev, "
        "a third-party service, to find known vulnerabilities. Off by default. Source code is never sent. "
        "Needs security:manage")
    load: LoadSettings | None = None


class CheckOut(BaseModel):
    key: Check
    name: str
    description: str
    enabled: bool
    ready: bool | None = Field(None, description="null when no environment_id was given")
    reason: str = Field("", description="What is missing when it is not ready")


class ChecksOut(BaseModel):
    checks: list[CheckOut]
    share_dependencies: bool
    load: LoadSettings


class DatabaseIn(BaseModel):
    url: str = Field(
        min_length=1, max_length=2000, repr=False,
        description="postgresql://user:password@host:5432/name, mysql://user:password@host:3306/name or "
        "sqlite:////absolute/path. Use an account that can only read. Optional: ?sslmode=disable|require|verify-full")
    tables: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field([], max_length=500, description="Empty = all")
    row_limit: int = Field(100_000, ge=1, le=5_000_000, description="Rows examined per table and check")


class DatabaseOut(BaseModel):
    """The connection string is write-only."""

    model_config = ConfigDict(from_attributes=True)
    id: str
    environment_id: str
    engine: str
    tables: list[str]
    row_limit: int
    updated_at: datetime


class LoadApprovalIn(LoadLimits):
    authorization_confirmed: bool = Field(
        False, description="You may send this much traffic to this application, and its owner and host agree")


class LoadApprovalOut(LoadLimits):
    model_config = ConfigDict(from_attributes=True)
    environment_id: str
    base_url: str = Field(description="The approval ends when the environment's address changes")
    valid: bool
    approved_by: str | None
    updated_at: datetime


class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    environment_id: str
    checks: list[Check] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def _once(self):
        self.checks = list(dict.fromkeys(self.checks))
        return self


class StartOut(BaseModel):
    run_id: str
    status: str
    needs_approval: bool
    approval_reasons: list[str]


class ResultOut(BaseModel):
    check: Check
    status: Literal["queued", "completed", "partial", "failed", "skipped"]
    reason: str = ""
    job_id: str | None = None
    findings: int = 0
    metrics: dict[str, Any] = {}
    evidence_ids: list[str] = []
