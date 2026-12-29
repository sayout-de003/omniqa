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
from typing import Any, Literal

from pydantic import BaseModel, Field

from .enums import (
    Autonomy,
    EvidenceLevel,
    EvidenceType,
    ExecutionResultStatus,
    FailureClassification,
    Operation,
)
from .scenario import Assertion, ScenarioSpec, Target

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


class LoadLimits(BaseModel):
    max_users: int = Field(10, ge=1, le=1000)
    max_requests_per_second: float = Field(20, gt=0, le=2000)
    max_seconds: int = Field(60, ge=5, le=3600)


class JobPolicy(BaseModel):
    policy_id: str | None = None
    autonomy: Autonomy = Autonomy.TEST
    allow_destructive: bool = False
    allow_security_active: bool = False
    allowed_apps: list[str] = Field([], description="Desktop jobs may launch and control only these")
    is_production: bool = False
    load: LoadLimits | None = Field(None, description="None = load tests are not approved for this environment")
    network: NetworkPolicy
    budget: Budget = Budget()


class RepositorySource(BaseModel):
    clone_url: str | None = None
    token: str | None = Field(None, repr=False)
    git_user: str = Field("x-access-token", description="Git user name that goes with the token")
    branch: str | None = None
    commit_sha: str | None = None
    local_path: str | None = None


class DiscoverInput(BaseModel):
    base_url: str
    roles: list[str] = Field([], description="Explored in this order, always after guest")
    mode: str = Field("autonomous", description="autonomous, guided, targeted, risk, regression or post_deploy")
    focus_urls: list[str] = Field([], description="guided: only these and what they link to. Otherwise extra starting points")
    focus_routes: list[str] = Field([], description="targeted: route prefixes that belong to the chosen features")
    priority_routes: dict[str, float] = Field({}, description="route -> 0..1, from feature risk, past defects or changed files")
    known_routes: list[str] = Field([], description="post_deploy: routes seen before. Any other route is new")
    exclude_patterns: list[str] = []
    openapi_url: str | None = None
    graphql_url: str | None = Field(None, description="None = look at the usual addresses and at observed traffic")


class ApiAuth(BaseModel):
    """How the application's API signs people in, as its specification or observed traffic states it."""

    token_url: str
    body: Literal["json", "form"] = "json"
    username_field: str = "username"
    password_field: str = "password"  # noqa: S105 - a field name
    token_path: str | None = Field(None, description="Dotted JSON path; None = look in the usual places")


class ExecuteScenarioInput(BaseModel):
    base_url: str
    api_auth: ApiAuth | None = Field(None, description="Used for http_request steps unless the account has its own api_login_url")
    scenario: ScenarioSpec
    scenario_execution_id: str
    record_video: bool = False
    browser: Literal["chromium", "firefox", "webkit"] | None = Field(None, description="None = the worker's own browser")


class AuditInput(BaseModel):
    base_url: str
    urls: list[str]
    role: str | None = None
    checks: list[str] = ["accessibility", "visual", "security_headers", "performance", "layout"]  # and "ux"
    baselines: dict[str, str] = Field({}, description="'<url>|<view>' -> evidence id of the approved baseline. A view is "
                                      "'<w>x<h>', then ';dark', ';reduced-motion' or ';c-<hash>' for a variant or component")
    mask_selectors: list[str] = []
    components: list[str] = Field([], description="CSS selectors, each compared on its own")
    color_schemes: list[Literal["light", "dark"]] = ["light"]
    reduced_motion: bool = Field(False, description="Also check the page for visitors who asked for less motion")
    dialog_openers: dict[str, list[Target]] = Field({}, description="url -> controls that opened a dialog while exploring")
    viewports: list[tuple[int, int]] = [(1280, 800), (390, 844)]


class AnalyzeRepositoryInput(BaseModel):
    source: RepositorySource


class ReplayTarget(BaseModel):
    """How to start the patched application inside the sandbox and repeat the original failure against it."""

    start_command: list[str]
    port: int = Field(ge=1, le=65535)
    ready_path: str = "/"
    scenario: ScenarioSpec
    setup_commands: list[list[str]] = Field([], description="Run once before the start, for example a build or a migration")
    environment: dict[str, str] = Field({}, description="Not secret. For the application and its setup only")
    api_auth: ApiAuth | None = Field(None, description="As in ExecuteScenarioInput, with a path as token_url")


class RepairVerifyInput(BaseModel):
    source: RepositorySource
    replay: ReplayTarget | None = None
    patch: str = Field(description="Unified diff")
    test_command: list[str] | None = Field(None, description="argv; detected when absent")
    baseline_first: bool = Field(True, description="Run the suite unpatched first, to separate existing failures")


class MobileScenarioInput(ExecuteScenarioInput):
    platform: Literal["android", "ios"]
    app_id: str = Field(description="Android package or iOS bundle id")
    build_evidence_id: str | None = Field(None, description="APK or zipped .app to install; None = already installed")
    device: str | None = Field(None, description="Emulator, simulator or device id; None = the worker's default")


class MobileDiscoverInput(BaseModel):
    platform: Literal["android", "ios"]
    app_id: str = Field(description="Android package or iOS bundle id")
    build_evidence_id: str | None = Field(None, description="APK or zipped .app to install; None = already installed")
    device: str | None = Field(None, description="Emulator, simulator or device id; None = the worker's default")


class DesktopDiscoverInput(BaseModel):
    app_id: str = Field(description="One of the job's allowed apps: a path, bundle id or name")


class DatabaseCheckInput(BaseModel):
    """The connection string is in LeasedJob.secrets['database_url']."""

    engine: Literal["postgresql", "mysql", "sqlite"]
    checks: list[str] = ["foreign_keys", "duplicates", "nulls", "constraints", "indexes"]
    tables: list[str] = Field([], description="Empty = all")
    expected_models: list[dict[str, Any]] = Field([], description="Models found in source, to compare with the real schema")
    row_limit: int = Field(100_000, ge=1)


class LoadRequest(BaseModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "GET"
    path: str
    json_body: Any | None = None
    weight: int = Field(1, ge=1)


class LoadInput(BaseModel):
    base_url: str
    profile: Literal["smoke", "baseline", "load", "stress", "spike", "soak", "recovery"] = "smoke"
    requests: list[LoadRequest] = Field(min_length=1)
    role: str | None = None
    users: int = Field(1, ge=1)
    seconds: int = Field(30, ge=5)
    thresholds: dict[str, float] = Field({}, description="p95_ms, error_rate, min_rps")


class SecurityScanInput(BaseModel):
    source: RepositorySource
    checks: list[str] = ["rules", "dependencies"]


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
    secrets: dict[str, str] = Field({}, repr=False, description="Other credentials, decrypted at lease time and never stored")


class HeartbeatReply(BaseModel):
    cancel: bool = False
    pause: bool = False
    lease_expires_at: datetime
    watch: bool = Field(False, description="Somebody is looking at this run: send live pictures")


class LiveInput(BaseModel):
    """What a person who took over did. Coordinates are shares of the picture, from 0 to 1."""

    kind: Literal["click", "move", "wheel", "text", "key", "back", "reload", "goto"]
    x: float = Field(0, ge=0, le=1)
    y: float = Field(0, ge=0, le=1)
    dx: float = Field(0, ge=-5000, le=5000)
    dy: float = Field(0, ge=-5000, le=5000)
    count: int = Field(1, ge=1, le=3)
    button: Literal["left", "right", "middle"] = "left"
    text: str = Field("", max_length=2000, repr=False, description="Text to type, a key such as Control+a, or an address")


class LiveFrame(BaseModel):
    """Kept for seconds only and never stored as evidence."""

    mime_type: Literal["image/jpeg", "image/png"] = "image/jpeg"
    data: str | None = Field(None, max_length=3_000_000, description="Base64. None = nothing new to see")
    width: int = 0
    height: int = 0
    url: str = Field("", max_length=2000)
    control: bool = Field(False, description="A person can take over")


class LiveReply(BaseModel):
    watch: bool
    held: bool = Field(description="A person has taken over: wait, and apply `inputs`")
    inputs: list[LiveInput] = []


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
    replay: ScenarioResult | None = Field(None, description="None = the original failure was not repeated on the patch")
    replay_before: ScenarioResult | None = Field(None, description="The same scenario without the patch, where it should fail")
    replay_note: str = Field("", description="Why the scenario was not repeated, or only in part")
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
    Operation.MOBILE_EXECUTE_SCENARIO: MobileScenarioInput,
    Operation.MOBILE_DISCOVER: MobileDiscoverInput,
    Operation.DESKTOP_DISCOVER: DesktopDiscoverInput,
    Operation.DATABASE_CHECK: DatabaseCheckInput,
    Operation.PERFORMANCE_LOAD: LoadInput,
    Operation.SECURITY_SCAN: SecurityScanInput,
}  # LOGIC_STATEFUL is added by quality.py, which builds on this module
