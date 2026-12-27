"""Execution protocol between the control plane and every worker, cloud or local.

A worker holds no database, Temporal or organisation credentials. It polls outbound over HTTP:

  POST /internal/v1/jobs/lease                 worker token       -> 200 LeasedJob | 204
  POST /internal/v1/jobs/{id}/heartbeat        execution token    -> HeartbeatReply
  POST /internal/v1/jobs/{id}/events           execution token    list[JobEvent]
  POST /internal/v1/jobs/{id}/evidence         execution token    multipart: file + meta(EvidenceMeta JSON) -> EvidenceReceipt
  GET  /internal/v1/jobs/{id}/evidence/{eid}   execution token    evidence of the same project (baselines, patches)
  POST /internal/v1/jobs/{id}/complete         execution token    JobResult (idempotent on lease_id)

Both tokens go in `Authorization: Bearer`. The execution token is a JWT scoped to one job and lease.
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from .enums import (
    Autonomy,
    EvidenceLevel,
    EvidenceType,
    ExecutionResultStatus,
    FailureClassification,
    Operation,
)
from .scenario import Assertion, ScenarioSpec

PROTOCOL_VERSION = "1.0"


class LeaseRequest(BaseModel):
    protocol_version: str = PROTOCOL_VERSION
    worker_name: str
    worker_version: str
    operations: list[Operation]
    local_paths: list[str] = Field([], description="Directories a local agent lets the platform read")


class Account(BaseModel):
    role: str
    username: str = Field(repr=False)
    password: str = Field(repr=False)
    login_url: str | None = None
    # Optional explicit recipe; auto-detected when absent.
    username_selector: str | None = None
    password_selector: str | None = None
    submit_selector: str | None = None
    api_login_url: str | None = None
    api_token_path: str | None = Field(None, description="Dotted JSON path of the bearer token")


class NetworkPolicy(BaseModel):
    allowed_hosts: list[str] = Field(description="host or host:port; the only destinations for test traffic")
    allow_private: bool = Field(False, description="True only for jobs leased to an organisation's own local agent")
    max_requests: int = 5000
    requests_per_second: float = 20


class Budget(BaseModel):
    timeout_seconds: int = 300
    max_actions: int = 150
    max_depth: int = 6
    max_states: int = 60


class JobPolicy(BaseModel):
    policy_id: str | None = None
    autonomy: Autonomy = Autonomy.TEST
    allow_destructive: bool = False
    allow_security_active: bool = False
    allowed_apps: list[str] = Field([], description="Desktop jobs may launch and control only these")
    is_production: bool = False
    network: NetworkPolicy
    budget: Budget = Budget()


class RepositorySource(BaseModel):
    clone_url: str | None = None
    token: str | None = Field(None, repr=False)
    branch: str | None = None
    commit_sha: str | None = None
    local_path: str | None = None


class DiscoverInput(BaseModel):
    base_url: str
    roles: list[str] = Field([], description="Explored in this order, always after guest")
    mode: str = "autonomous"
    focus_urls: list[str] = []
    exclude_patterns: list[str] = []
    openapi_url: str | None = None


class ExecuteScenarioInput(BaseModel):
    base_url: str
    scenario: ScenarioSpec
    scenario_execution_id: str
    record_video: bool = False


class AuditInput(BaseModel):
    base_url: str
    urls: list[str]
    role: str | None = None
    checks: list[str] = ["accessibility", "visual", "security_headers", "performance", "layout"]
    baselines: dict[str, str] = Field({}, description="'<url>|<viewport>' -> evidence id of the approved baseline")
    mask_selectors: list[str] = []
    viewports: list[tuple[int, int]] = [(1280, 800), (390, 844)]


class AnalyzeRepositoryInput(BaseModel):
    source: RepositorySource


class RepairVerifyInput(BaseModel):
    source: RepositorySource
    patch: str = Field(description="Unified diff")
    test_command: list[str] | None = Field(None, description="argv; detected when absent")
    baseline_first: bool = Field(True, description="Run the suite unpatched first, to separate existing failures")


class ConnectionCheckInput(BaseModel):
    base_url: str | None = None
    source: RepositorySource | None = None


class Job(BaseModel):
    protocol_version: str = PROTOCOL_VERSION
    job_id: str
    idempotency_key: str
    organization_id: str
    project_id: str
    run_id: str | None
    environment_id: str | None = None
    application_version: str | None = None
    operation: Operation
    input: dict[str, Any] = Field(description="Validates against INPUT_MODELS[operation]")
    policy: JobPolicy
    trace_id: str
    attempt: int = 1


class LeasedJob(BaseModel):
    job: Job
    lease_id: str
    lease_expires_at: datetime
    heartbeat_seconds: int = 5
    execution_token: str = Field(repr=False)
    accounts: list[Account] = Field([], description="Only the roles this job needs")


class HeartbeatReply(BaseModel):
    cancel: bool = False
    pause: bool = False
    lease_expires_at: datetime


class JobEvent(BaseModel):
    type: str = Field(description="step.planned, step.observed, state.discovered, console.error, log, ...")
    message: str
    data: dict[str, Any] = {}
    at: datetime


class EvidenceMeta(BaseModel):
    type: EvidenceType
    mime_type: str
    sha256: str
    label: str = ""
    scenario_execution_id: str | None = None
    data: dict[str, Any] = Field({}, description="url, viewport, step index, ...")


class EvidenceReceipt(BaseModel):
    evidence_id: str
    sha256: str
    size: int


class AssertionResult(BaseModel):
    step_index: int
    assertion: Assertion
    passed: bool | None = Field(description="None = could not be evaluated")
    expected: str = ""
    actual: str = ""
    evidence_level: EvidenceLevel = EvidenceLevel.DETERMINISTIC


class StepResult(BaseModel):
    index: int
    title: str
    status: ExecutionResultStatus
    error: str | None = None
    duration_ms: float = 0
    url: str | None = None
    screenshot_evidence_id: str | None = None


class ScenarioResult(BaseModel):
    status: ExecutionResultStatus
    failure_classification: FailureClassification | None = None
    summary: str = ""
    steps: list[StepResult] = []
    assertions: list[AssertionResult] = []
    failed_requests: list[dict[str, Any]] = Field([], description="method, url, route, status, body excerpt")
    requests: list[dict[str, Any]] = Field([], description="method, route, status of in-scope requests, for correlation")
    console_errors: list[str] = []
    cleanup_ok: bool | None = None
    environment: dict[str, str] = Field({}, description="browser, browser version, viewport, worker version")


class RepairVerifyResult(BaseModel):
    patch_applied: bool
    baseline: dict[str, Any] | None = Field(None, description="passed, failed, failures[], exit_code")
    patched: dict[str, Any] | None = None
    new_failures: list[str] = []
    fixed: list[str] = []
    sandbox: str = Field("", description="Isolation backend that was used")
    error: str | None = None


class JobResult(BaseModel):
    """`status` is about the job; what was learned about the application is in `output`."""

    lease_id: str
    ok: bool = Field(description="The job ran to its end, whatever the scenario's outcome")
    failure_classification: FailureClassification | None = None
    error: str | None = None
    retryable: bool = False
    output: dict[str, Any] = Field({}, description="Small results inline. ScenarioResult, RepairVerifyResult, "
                                   "{'bundle_evidence_id': ...} for discover/analyze, "
                                   "{'observations': [...], 'metrics': {...}} for audit, "
                                   "{'reachable': bool, 'detail': str} for connection.check")
    evidence_ids: list[str] = []
    usage: dict[str, float] = Field({}, description="browser_seconds, api_requests, analysis_seconds, video_seconds, ...")
    started_at: datetime
    finished_at: datetime


INPUT_MODELS: dict[Operation, type[BaseModel]] = {
    Operation.BROWSER_DISCOVER: DiscoverInput,
    Operation.BROWSER_EXECUTE_SCENARIO: ExecuteScenarioInput,
    Operation.API_EXECUTE_SCENARIO: ExecuteScenarioInput,
    Operation.DESKTOP_EXECUTE_SCENARIO: ExecuteScenarioInput,
    Operation.BROWSER_AUDIT: AuditInput,
    Operation.REPOSITORY_ANALYZE: AnalyzeRepositoryInput,
    Operation.REPAIR_VERIFY: RepairVerifyInput,
    Operation.CONNECTION_CHECK: ConnectionCheckInput,
}
