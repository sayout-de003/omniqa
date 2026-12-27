"""Data model. Every table whose class derives from TenantRow has organization_id and row-level security."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from ..core.ids import new_id


def now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention={
        "ix": "ix_%(table_name)s_%(column_0_N_name)s", "uq": "uq_%(table_name)s_%(column_0_N_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s", "pk": "pk_%(table_name)s",
    })
    type_annotation_map = {
        datetime: DateTime(timezone=True), dict[str, Any]: JSONB, list[Any]: JSONB, list[str]: ARRAY(String),
    }


def pk(prefix: str):
    return mapped_column(String(40), primary_key=True, default=lambda: new_id(prefix))


def ref(target: str, *, ondelete: str = "CASCADE", **kw):
    return mapped_column(String(40), ForeignKey(f"{target}.id", ondelete=ondelete), **kw)


def opt(target: str, **kw):
    return ref(target, ondelete="SET NULL", nullable=True, **kw)


class Stamped:
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class TenantRow(Stamped):
    organization_id: Mapped[str] = mapped_column(
        String(40), ForeignKey("organizations.id", ondelete="CASCADE"), index=True)


# ---------------------------------------------------------------- identity (not tenant-owned)
class Organization(Base, Stamped):
    __tablename__ = "organizations"
    id: Mapped[str] = pk("org")
    name: Mapped[str] = mapped_column(String(120))
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    settings: Mapped[dict[str, Any]] = mapped_column(default=dict)
    retention_days: Mapped[int] = mapped_column(default=90)
    deleted_at: Mapped[datetime | None]


class User(Base, Stamped):
    __tablename__ = "users"
    id: Mapped[str] = pk("user")
    email: Mapped[str] = mapped_column(String(254), unique=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str | None] = mapped_column(Text)
    email_verified_at: Mapped[datetime | None]
    failed_logins: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[datetime | None]
    disabled_at: Mapped[datetime | None]


class UserSession(Base, Stamped):
    __tablename__ = "user_sessions"
    id: Mapped[str] = pk("sess")
    user_id: Mapped[str] = ref("users", index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(300), default="")


class OneTimeToken(Base, Stamped):
    """Password reset and email verification. Single use."""

    __tablename__ = "one_time_tokens"
    id: Mapped[str] = pk("ott")
    user_id: Mapped[str] = ref("users", index=True)
    purpose: Mapped[str] = mapped_column(String(30))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


# ---------------------------------------------------------------- organisation
class Role(Base, TenantRow):
    __tablename__ = "roles"
    __table_args__ = (UniqueConstraint("organization_id", "key"),)
    id: Mapped[str] = pk("role")
    key: Mapped[str] = mapped_column(String(60))
    name: Mapped[str] = mapped_column(String(80))
    permissions: Mapped[list[str]]
    built_in: Mapped[bool] = mapped_column(default=False)


class Membership(Base, TenantRow):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("organization_id", "user_id"),)
    id: Mapped[str] = pk("mem")
    user_id: Mapped[str] = ref("users", index=True)
    role_id: Mapped[str] = ref("roles", ondelete="RESTRICT")


class Invitation(Base, TenantRow):
    __tablename__ = "invitations"
    id: Mapped[str] = pk("inv")
    email: Mapped[str] = mapped_column(String(254))
    role_id: Mapped[str] = ref("roles")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    invited_by: Mapped[str | None] = opt("users")
    expires_at: Mapped[datetime]
    accepted_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class ApiKey(Base, TenantRow):
    __tablename__ = "api_keys"
    id: Mapped[str] = pk("key")
    name: Mapped[str] = mapped_column(String(80))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    token_hint: Mapped[str] = mapped_column(String(12))
    scopes: Mapped[list[str]]
    created_by: Mapped[str] = ref("users")
    expires_at: Mapped[datetime | None]
    last_used_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class AuditEvent(Base, TenantRow):
    """Append-only: the app role has no UPDATE or DELETE on this table."""

    __tablename__ = "audit_events"
    __table_args__ = (Index(None, "organization_id", "created_at"),)
    id: Mapped[str] = pk("aud")
    actor_type: Mapped[str] = mapped_column(String(20))  # user | api_key | worker | system
    actor_id: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(80))
    target_type: Mapped[str] = mapped_column(String(40), default="")
    target_id: Mapped[str] = mapped_column(String(80), default="")
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
    ip: Mapped[str] = mapped_column(String(64), default="")
    request_id: Mapped[str] = mapped_column(String(40), default="")


class Workspace(Base, TenantRow):
    __tablename__ = "workspaces"
    id: Mapped[str] = pk("ws")
    name: Mapped[str] = mapped_column(String(120))


# ---------------------------------------------------------------- project and connections
class Project(Base, TenantRow):
    __tablename__ = "projects"
    id: Mapped[str] = pk("proj")
    workspace_id: Mapped[str] = ref("workspaces", index=True)
    name: Mapped[str] = mapped_column(String(120))
    description: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(30), default="created")  # PRD section 7
    autonomy: Mapped[str] = mapped_column(String(10), default="test")
    budgets: Mapped[dict[str, Any]] = mapped_column(default=dict)  # Budget fields + monthly_browser_seconds, ...
    quality_gate: Mapped[dict[str, Any]] = mapped_column(default=dict)
    exclude_patterns: Mapped[list[str]] = mapped_column(default=list)
    archived_at: Mapped[datetime | None]


class Integration(Base, TenantRow):
    """github, slack, webhook, ... Secrets are in `secret`, encrypted with purpose integration:<id>."""

    __tablename__ = "integrations"
    id: Mapped[str] = pk("intg")
    kind: Mapped[str] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(120), default="")
    state: Mapped[str] = mapped_column(String(30), default="pending_authorization")
    state_detail: Mapped[str] = mapped_column(Text, default="")
    external_id: Mapped[str | None] = mapped_column(String(120), index=True)  # GitHub installation id
    config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    secret: Mapped[str | None] = mapped_column(Text)


class WorkerAgent(Base, TenantRow):
    """A customer's local agent. Cloud pool workers are not rows here."""

    __tablename__ = "worker_agents"
    id: Mapped[str] = pk("agent")
    name: Mapped[str] = mapped_column(String(120))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    operations: Mapped[list[str]] = mapped_column(default=list)
    local_paths: Mapped[list[str]] = mapped_column(default=list)
    version: Mapped[str] = mapped_column(String(40), default="")
    last_seen_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class Repository(Base, TenantRow):
    __tablename__ = "repositories"
    id: Mapped[str] = pk("repo")
    project_id: Mapped[str] = ref("projects", index=True)
    integration_id: Mapped[str | None] = opt("integrations")
    provider: Mapped[str] = mapped_column(String(20))  # github | git | local
    full_name: Mapped[str] = mapped_column(String(300))  # owner/name, clone URL or local path
    default_branch: Mapped[str] = mapped_column(String(200), default="main")
    agent_id: Mapped[str | None] = opt("worker_agents")
    state: Mapped[str] = mapped_column(String(30), default="validating")
    state_detail: Mapped[str] = mapped_column(Text, default="")


class RepositorySnapshot(Base, TenantRow):
    __tablename__ = "repository_snapshots"
    id: Mapped[str] = pk("snap")
    repository_id: Mapped[str] = ref("repositories", index=True)
    commit_sha: Mapped[str | None] = mapped_column(String(64), index=True)
    branch: Mapped[str | None] = mapped_column(String(200))
    bundle_evidence_id: Mapped[str | None] = mapped_column(String(40))
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)  # languages, frameworks, counts, unresolved


class Application(Base, TenantRow):
    __tablename__ = "applications"
    id: Mapped[str] = pk("app")
    project_id: Mapped[str] = ref("projects", index=True)
    name: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(20), default="web")  # web | api | desktop | android | ios


class ApplicationVersion(Base, TenantRow):
    __tablename__ = "application_versions"
    __table_args__ = (UniqueConstraint("application_id", "version"),)
    id: Mapped[str] = pk("ver")
    application_id: Mapped[str] = ref("applications")
    version: Mapped[str] = mapped_column(String(120))
    commit_sha: Mapped[str | None] = mapped_column(String(64))


class Environment(Base, TenantRow):
    __tablename__ = "environments"
    id: Mapped[str] = pk("env")
    project_id: Mapped[str] = ref("projects", index=True)
    application_id: Mapped[str | None] = opt("applications")
    name: Mapped[str] = mapped_column(String(80))
    base_url: Mapped[str] = mapped_column(Text, default="")
    allowed_hosts: Mapped[list[str]] = mapped_column(default=list)
    is_production: Mapped[bool] = mapped_column(default=False)
    allow_destructive: Mapped[bool] = mapped_column(default=False)
    allow_security_active: Mapped[bool] = mapped_column(default=False)
    allowed_apps: Mapped[list[str]] = mapped_column(default=list)
    agent_id: Mapped[str | None] = opt("worker_agents")  # set = reached only through this local agent
    openapi_url: Mapped[str | None] = mapped_column(Text)
    mask_selectors: Mapped[list[str]] = mapped_column(default=list)
    state: Mapped[str] = mapped_column(String(30), default="not_connected")
    state_detail: Mapped[str] = mapped_column(Text, default="")


class TestAccount(Base, TenantRow):
    """`secret` is JSON {username, password}, encrypted with purpose account:<id>. The API never returns it."""

    __test__ = False
    __tablename__ = "test_accounts"
    __table_args__ = (UniqueConstraint("environment_id", "role"),)
    id: Mapped[str] = pk("acct")
    environment_id: Mapped[str] = ref("environments")
    role: Mapped[str] = mapped_column(String(60))
    secret: Mapped[str] = mapped_column(Text)
    login: Mapped[dict[str, Any]] = mapped_column(default=dict)  # non-secret Account fields


# ---------------------------------------------------------------- application intelligence
class Feature(Base, TenantRow):
    __tablename__ = "discovered_features"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = pk("feat")
    project_id: Mapped[str] = ref("projects")
    key: Mapped[str] = mapped_column(String(300))
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    sources: Mapped[list[str]] = mapped_column(default=list)
    confidence: Mapped[str] = mapped_column(String(10), default="medium")
    status: Mapped[str] = mapped_column(String(20), default="needs_validation")
    review: Mapped[str] = mapped_column(String(20), default="pending")  # pending | approved | excluded | merged
    merged_into_id: Mapped[str | None] = opt("discovered_features")
    roles: Mapped[list[str]] = mapped_column(default=list)
    risk: Mapped[str] = mapped_column(String(10), default="medium")
    last_observed_at: Mapped[datetime | None]


class GraphNode(Base, TenantRow):
    __tablename__ = "graph_nodes"
    __table_args__ = (UniqueConstraint("project_id", "kind", "key"),)
    id: Mapped[str] = pk("node")
    project_id: Mapped[str] = ref("projects")
    kind: Mapped[str] = mapped_column(String(30))  # feature page form endpoint handler symbol model test scenario finding role
    key: Mapped[str] = mapped_column(String(500))
    label: Mapped[str] = mapped_column(String(300))
    origin: Mapped[str] = mapped_column(String(20))  # DiscoverySource
    confidence: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))  # VerificationStatus
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    application_version: Mapped[str | None] = mapped_column(String(120))
    evidence_id: Mapped[str | None] = mapped_column(String(40))
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
    last_observed_at: Mapped[datetime | None]


class GraphEdge(Base, TenantRow):
    __tablename__ = "graph_edges"
    __table_args__ = (UniqueConstraint("from_id", "to_id", "kind"),)
    id: Mapped[str] = pk("edge")
    project_id: Mapped[str] = ref("projects", index=True)
    from_id: Mapped[str] = ref("graph_nodes")
    to_id: Mapped[str] = ref("graph_nodes", index=True)
    kind: Mapped[str] = mapped_column(String(30))
    origin: Mapped[str] = mapped_column(String(20))
    confidence: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    application_version: Mapped[str | None] = mapped_column(String(120))
    evidence_id: Mapped[str | None] = mapped_column(String(40))
    last_observed_at: Mapped[datetime | None]


# ---------------------------------------------------------------- scenarios and execution
class Scenario(Base, TenantRow):
    __tablename__ = "scenarios"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = pk("scn")
    project_id: Mapped[str] = ref("projects")
    feature_id: Mapped[str | None] = opt("discovered_features", index=True)
    key: Mapped[str] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(300))
    category: Mapped[str] = mapped_column(String(30))
    risk: Mapped[str] = mapped_column(String(10))
    priority: Mapped[int]
    adapter: Mapped[str] = mapped_column(String(20))
    origin: Mapped[str] = mapped_column(String(20), default="generated")  # generated | llm | manual
    state: Mapped[str] = mapped_column(String(20), default="draft")  # draft | approved | disabled | archived
    quarantined: Mapped[bool] = mapped_column(default=False)
    current_version: Mapped[int] = mapped_column(default=1)
    owner_id: Mapped[str | None] = opt("users")


class ScenarioVersion(Base, TenantRow):
    """Immutable. An edit creates a new version."""

    __tablename__ = "scenario_versions"
    __table_args__ = (UniqueConstraint("scenario_id", "version"),)
    id: Mapped[str] = pk("scv")
    scenario_id: Mapped[str] = ref("scenarios")
    version: Mapped[int]
    spec: Mapped[dict[str, Any]]  # ScenarioSpec
    author: Mapped[str] = mapped_column(String(40), default="system")


class TestSuite(Base, TenantRow):
    __test__ = False
    __tablename__ = "test_suites"
    id: Mapped[str] = pk("suite")
    project_id: Mapped[str] = ref("projects", index=True)
    name: Mapped[str] = mapped_column(String(120))
    scenario_ids: Mapped[list[str]] = mapped_column(default=list)


class Schedule(Base, TenantRow):
    __tablename__ = "schedules"
    id: Mapped[str] = pk("sched")
    project_id: Mapped[str] = ref("projects", index=True)
    environment_id: Mapped[str] = ref("environments")
    name: Mapped[str] = mapped_column(String(120))
    cron: Mapped[str] = mapped_column(String(100))
    run_config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    enabled: Mapped[bool] = mapped_column(default=True)


class TestRun(Base, TenantRow):
    __test__ = False
    __tablename__ = "test_runs"
    __table_args__ = (Index(None, "project_id", "created_at"),)
    id: Mapped[str] = pk("run")
    project_id: Mapped[str] = ref("projects")
    environment_id: Mapped[str] = ref("environments")
    repository_id: Mapped[str | None] = opt("repositories")
    kind: Mapped[str] = mapped_column(String(20), default="full")  # full discovery regression targeted verify
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual api schedule commit pull_request
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    status_detail: Mapped[str] = mapped_column(Text, default="")
    config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    branch: Mapped[str | None] = mapped_column(String(200))
    pull_request: Mapped[int | None]
    application_version: Mapped[str | None] = mapped_column(String(120))
    trace_id: Mapped[str] = mapped_column(String(40), default=lambda: new_id("tr"))
    idempotency_key: Mapped[str | None] = mapped_column(String(120), unique=True)
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    gate: Mapped[dict[str, Any]] = mapped_column(default=dict)  # {passed, rules: [...]}
    pause_requested: Mapped[bool] = mapped_column(default=False)
    cancel_requested: Mapped[bool] = mapped_column(default=False)
    approved_by: Mapped[str | None] = opt("users")  # needed for production or destructive runs
    created_by: Mapped[str | None] = mapped_column(String(40))
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class TestJob(Base, TenantRow):
    __test__ = False
    __tablename__ = "test_jobs"
    __table_args__ = (Index(None, "status", "operation", "created_at"),)
    id: Mapped[str] = pk("job")
    project_id: Mapped[str] = ref("projects")
    run_id: Mapped[str | None] = ref("test_runs", nullable=True, index=True)
    environment_id: Mapped[str | None] = opt("environments")
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)
    operation: Mapped[str] = mapped_column(String(40))
    agent_id: Mapped[str | None] = opt("worker_agents")  # null = cloud pool
    payload: Mapped[dict[str, Any]]  # protocol.Job, never holds secrets
    account_roles: Mapped[list[str]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(String(20), default="queued")
    attempt: Mapped[int] = mapped_column(default=0)
    max_attempts: Mapped[int] = mapped_column(default=3)
    available_at: Mapped[datetime] = mapped_column(default=now)
    lease_id: Mapped[str | None] = mapped_column(String(40))
    lease_expires_at: Mapped[datetime | None]
    worker_name: Mapped[str] = mapped_column(String(120), default="")
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # protocol.JobResult
    finished_at: Mapped[datetime | None]


class ScenarioExecution(Base, TenantRow):
    __tablename__ = "scenario_executions"
    __table_args__ = (UniqueConstraint("run_id", "scenario_version_id", "purpose", "attempt"),)
    id: Mapped[str] = pk("exec")
    project_id: Mapped[str] = ref("projects")
    run_id: Mapped[str] = ref("test_runs")
    scenario_id: Mapped[str] = ref("scenarios", index=True)
    scenario_version_id: Mapped[str] = ref("scenario_versions")
    job_id: Mapped[str | None] = opt("test_jobs")
    purpose: Mapped[str] = mapped_column(String(20), default="test")  # test | reproduce | verify_fix
    attempt: Mapped[int] = mapped_column(default=1)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued running + ExecutionResultStatus
    flaky: Mapped[bool] = mapped_column(default=False)
    failure_classification: Mapped[str | None] = mapped_column(String(30))
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # protocol.ScenarioResult
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class ExecutionEvent(Base, TenantRow):
    """Immutable timeline. `id` orders events and is the SSE Last-Event-ID."""

    __tablename__ = "execution_events"
    __table_args__ = (Index(None, "run_id", "id"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = ref("test_runs")
    job_id: Mapped[str | None] = mapped_column(String(40))
    type: Mapped[str] = mapped_column(String(60))
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
    at: Mapped[datetime] = mapped_column(default=now)


class EvidenceAsset(Base, TenantRow):
    """Immutable. Redaction creates a new asset with derived_from_id set."""

    __tablename__ = "evidence_assets"
    id: Mapped[str] = pk("ev")
    project_id: Mapped[str] = ref("projects", index=True)
    run_id: Mapped[str | None] = ref("test_runs", nullable=True, index=True)
    job_id: Mapped[str | None] = mapped_column(String(40))
    scenario_execution_id: Mapped[str | None] = opt("scenario_executions", index=True)
    type: Mapped[str] = mapped_column(String(30))
    label: Mapped[str] = mapped_column(String(300), default="")
    storage_key: Mapped[str] = mapped_column(Text)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    mime_type: Mapped[str] = mapped_column(String(100))
    size: Mapped[int] = mapped_column(BigInteger)
    data: Mapped[dict[str, Any]] = mapped_column(default=dict)
    application_version: Mapped[str | None] = mapped_column(String(120))
    environment_id: Mapped[str | None] = mapped_column(String(40))
    redaction_status: Mapped[str] = mapped_column(String(20), default="original")  # original | redacted
    derived_from_id: Mapped[str | None] = mapped_column(String(40))
    expires_at: Mapped[datetime | None]


class VisualBaseline(Base, TenantRow):
    __tablename__ = "visual_baselines"
    __table_args__ = (UniqueConstraint("environment_id", "url", "viewport"),)
    id: Mapped[str] = pk("base")
    project_id: Mapped[str] = ref("projects")
    environment_id: Mapped[str] = ref("environments")
    url: Mapped[str] = mapped_column(Text)
    viewport: Mapped[str] = mapped_column(String(20))
    evidence_id: Mapped[str] = ref("evidence_assets")
    approved_by: Mapped[str | None] = opt("users")


# ---------------------------------------------------------------- findings and repair
class Finding(Base, TenantRow):
    __tablename__ = "findings"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = pk("find")
    project_id: Mapped[str] = ref("projects")
    environment_id: Mapped[str | None] = opt("environments")
    feature_id: Mapped[str | None] = opt("discovered_features")
    scenario_id: Mapped[str | None] = opt("scenarios")
    first_run_id: Mapped[str | None] = opt("test_runs")
    last_run_id: Mapped[str | None] = opt("test_runs", index=True)
    key: Mapped[str] = mapped_column(String(400))  # dedup key across runs
    title: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, default="")
    classification: Mapped[str] = mapped_column(String(40))
    severity: Mapped[str] = mapped_column(String(10))
    confidence: Mapped[str] = mapped_column(String(10))
    evidence_level: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(20), default="open")  # open triaged fixed verified_fixed dismissed
    dismiss_reason: Mapped[str] = mapped_column(Text, default="")
    page_url: Mapped[str] = mapped_column(Text, default="")
    expected: Mapped[str] = mapped_column(Text, default="")
    actual: Mapped[str] = mapped_column(Text, default="")
    reproduction: Mapped[list[Any]] = mapped_column(default=list)
    reproduced_count: Mapped[int] = mapped_column(default=0)
    attempted_count: Mapped[int] = mapped_column(default=0)
    source_refs: Mapped[list[Any]] = mapped_column(default=list)  # discovery.SourceRef + reason, confidence
    root_cause: Mapped[dict[str, Any]] = mapped_column(default=dict)  # text, evidence_level, confidence, basis[]
    remediation: Mapped[str] = mapped_column(Text, default="")
    application_version: Mapped[str | None] = mapped_column(String(120))
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    assignee_id: Mapped[str | None] = opt("users")


class FindingEvidence(Base, TenantRow):
    __tablename__ = "finding_evidence"
    __table_args__ = (UniqueConstraint("finding_id", "evidence_id"),)
    id: Mapped[str] = pk("fe")
    finding_id: Mapped[str] = ref("findings")
    evidence_id: Mapped[str] = ref("evidence_assets")


class RepairProposal(Base, TenantRow):
    __tablename__ = "repair_proposals"
    id: Mapped[str] = pk("fix")
    project_id: Mapped[str] = ref("projects")
    finding_id: Mapped[str] = ref("findings", index=True)
    repository_id: Mapped[str] = ref("repositories")
    base_commit: Mapped[str] = mapped_column(String(64))
    # drafting | proposed | verifying | verified | verification_failed | approved | rejected | pr_open | merged
    status: Mapped[str] = mapped_column(String(24), default="drafting")
    strategy: Mapped[str] = mapped_column(Text, default="")
    patch: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str] = mapped_column(String(40), default="llm")  # llm | user id
    warnings: Mapped[list[Any]] = mapped_column(default=list)  # weakened assertions, skipped tests, ...
    confidence: Mapped[str] = mapped_column(String(10), default="low")
    decided_by: Mapped[str | None] = opt("users")
    branch: Mapped[str | None] = mapped_column(String(200))
    pull_request_url: Mapped[str | None] = mapped_column(Text)


class RepairExecution(Base, TenantRow):
    __tablename__ = "repair_executions"
    id: Mapped[str] = pk("fixrun")
    proposal_id: Mapped[str] = ref("repair_proposals", index=True)
    job_id: Mapped[str | None] = opt("test_jobs")
    ok: Mapped[bool | None]
    result: Mapped[dict[str, Any]] = mapped_column(default=dict)  # protocol.RepairVerifyResult


class RegressionResult(Base, TenantRow):
    __tablename__ = "regression_results"
    id: Mapped[str] = pk("reg")
    run_id: Mapped[str] = ref("test_runs", index=True)
    baseline_run_id: Mapped[str | None] = opt("test_runs")
    newly_failing: Mapped[list[str]] = mapped_column(default=list)  # scenario ids
    newly_passing: Mapped[list[str]] = mapped_column(default=list)
    still_failing: Mapped[list[str]] = mapped_column(default=list)


# ---------------------------------------------------------------- reports, usage and billing
class Report(Base, TenantRow):
    __tablename__ = "reports"
    id: Mapped[str] = pk("rep")
    project_id: Mapped[str] = ref("projects", index=True)
    run_id: Mapped[str | None] = ref("test_runs", nullable=True)
    kind: Mapped[str] = mapped_column(String(30))
    data: Mapped[dict[str, Any]]


class UsageEvent(Base, TenantRow):
    __tablename__ = "usage_events"
    __table_args__ = (Index(None, "organization_id", "meter", "created_at"),)
    id: Mapped[str] = pk("use")
    project_id: Mapped[str | None] = opt("projects")
    run_id: Mapped[str | None] = opt("test_runs")
    meter: Mapped[str] = mapped_column(String(40))
    quantity: Mapped[float] = mapped_column(Float)
    idempotency_key: Mapped[str] = mapped_column(String(200), unique=True)


class Subscription(Base, TenantRow):
    __tablename__ = "subscriptions"
    __table_args__ = (UniqueConstraint("organization_id"),)
    id: Mapped[str] = pk("sub")
    plan: Mapped[str] = mapped_column(String(20), default="free")
    status: Mapped[str] = mapped_column(String(20), default="active")
    period_start: Mapped[datetime] = mapped_column(default=now)
    period_end: Mapped[datetime | None]
    spending_cap_inr: Mapped[int | None]
    limits_override: Mapped[dict[str, Any]] = mapped_column(default=dict)


class Invoice(Base, TenantRow):
    __tablename__ = "invoices"
    id: Mapped[str] = pk("invc")
    period_start: Mapped[datetime]
    period_end: Mapped[datetime]
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    lines: Mapped[list[Any]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(String(20), default="draft")


class NotificationDelivery(Base, TenantRow):
    __tablename__ = "notification_deliveries"
    id: Mapped[str] = pk("ntf")
    integration_id: Mapped[str] = ref("integrations")
    event: Mapped[str] = mapped_column(String(60))
    payload: Mapped[dict[str, Any]]
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)


TENANT_TABLES = sorted(
    m.local_table.name for m in Base.registry.mappers if issubclass(m.class_, TenantRow)
)
APPEND_ONLY_TABLES = ["audit_events", "execution_events", "scenario_versions", "usage_events"]
