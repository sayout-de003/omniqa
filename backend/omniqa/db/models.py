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
    text,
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
    method: Mapped[str] = mapped_column(String(10), default="password")  # password | sso
    # An SSO session is worth nothing outside the organisation whose identity provider vouched for the person.
    limited_to_org_id: Mapped[str | None] = ref("organizations", nullable=True, index=True)
    mfa_at: Mapped[datetime | None]
    step_up_at: Mapped[datetime | None]  # last time the person proved who they are


class OneTimeToken(Base, Stamped):
    """Password reset and email verification. Single use."""

    __tablename__ = "one_time_tokens"
    id: Mapped[str] = pk("ott")
    user_id: Mapped[str] = ref("users", index=True)
    purpose: Mapped[str] = mapped_column(String(30))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]


class UserMfa(Base, Stamped):
    """`secret` is the TOTP key, encrypted for the user id with purpose totp:<user id>."""

    __tablename__ = "user_mfa"
    id: Mapped[str] = pk("mfa")
    user_id: Mapped[str] = ref("users", unique=True)
    secret: Mapped[str | None] = mapped_column(Text)
    totp_confirmed_at: Mapped[datetime | None]
    last_step: Mapped[int | None] = mapped_column(BigInteger)  # a code works once
    failed_attempts: Mapped[int] = mapped_column(default=0)
    locked_until: Mapped[datetime | None]


class RecoveryCode(Base, Stamped):
    __tablename__ = "recovery_codes"
    id: Mapped[str] = pk("rcv")
    user_id: Mapped[str] = ref("users", index=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    used_at: Mapped[datetime | None]


class Passkey(Base, Stamped):
    __tablename__ = "passkeys"
    id: Mapped[str] = pk("pkey")
    user_id: Mapped[str] = ref("users", index=True)
    name: Mapped[str] = mapped_column(String(80), default="")
    credential_id: Mapped[str] = mapped_column(Text, unique=True)  # base64url
    public_key: Mapped[str] = mapped_column(Text)  # base64url COSE key
    sign_count: Mapped[int] = mapped_column(BigInteger, default=0)
    last_used_at: Mapped[datetime | None]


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
    provider: Mapped[str] = mapped_column(String(20))  # github | gitlab | bitbucket | git | local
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
    parent_id: Mapped[str | None] = opt("discovered_features")  # a capability belongs to an area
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
    origin: Mapped[str] = mapped_column(String(20), default="generated")  # generated | llm | manual | imported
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
    trigger: Mapped[str] = mapped_column(String(20), default="manual")  # manual api schedule commit pull_request deployment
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
    purpose: Mapped[str] = mapped_column(String(20), default="test")  # test | reproduce | verify_fix | compat:<browser> | recheck:<browser>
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
    viewport: Mapped[str] = mapped_column(String(60))  # with the theme and the component, see AuditInput.baselines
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
    impact: Mapped[str] = mapped_column(Text, default="")  # for the business or the user
    dimension: Mapped[str] = mapped_column(String(20), default="")  # quality.Dimension
    # {verdict: upheld | doubtful | rejected, checks: [{name, passed, detail}]}, by defect_intelligence/verify.py.
    # `reviews` beside them are what an AI agent thinks of it, see defect_intelligence/reviews.py
    verification: Mapped[dict[str, Any]] = mapped_column(default=dict)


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
    # drafting | proposed | verifying | verified | verification_failed | approved | rejected | pr_open | merged | closed
    status: Mapped[str] = mapped_column(String(24), default="drafting")
    strategy: Mapped[str] = mapped_column(Text, default="")
    patch: Mapped[str] = mapped_column(Text, default="")
    author: Mapped[str] = mapped_column(String(40), default="llm")  # llm | user id
    warnings: Mapped[list[Any]] = mapped_column(default=list)  # weakened assertions, skipped tests, ...
    confidence: Mapped[str] = mapped_column(String(10), default="low")
    suggested_test: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # path, content, explanation, added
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
    next_plan: Mapped[str | None] = mapped_column(String(20))  # takes effect at change_at
    change_at: Mapped[datetime | None]
    past_due_since: Mapped[datetime | None]


class Invoice(Base, TenantRow):
    __tablename__ = "invoices"
    id: Mapped[str] = pk("invc")
    period_start: Mapped[datetime]
    period_end: Mapped[datetime]
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    lines: Mapped[list[Any]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(String(20), default="draft")  # draft | open | paid | void
    kind: Mapped[str] = mapped_column(String(20), default="monthly")  # monthly | upgrade
    plan: Mapped[str | None] = mapped_column(String(20))  # upgrade: the plan that payment starts
    due_at: Mapped[datetime | None]
    paid_at: Mapped[datetime | None]


class NotificationDelivery(Base, TenantRow):
    __tablename__ = "notification_deliveries"
    __table_args__ = (UniqueConstraint("integration_id", "dedup_key"),)
    id: Mapped[str] = pk("ntf")
    integration_id: Mapped[str] = ref("integrations")
    event: Mapped[str] = mapped_column(String(60))
    payload: Mapped[dict[str, Any]]
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    delivered: Mapped[bool] = mapped_column(Boolean, default=False)
    dedup_key: Mapped[str | None] = mapped_column(String(160))  # the same event is queued once per target


# ---------------------------------------------------------------- owner: enterprise
class VerifiedDomain(Base, TenantRow):
    """An email domain the organisation proved to own. Only one organisation can hold a verified domain."""

    __tablename__ = "verified_domains"
    __table_args__ = (UniqueConstraint("organization_id", "domain"),
                      Index("uq_verified_domains_owner", "domain", unique=True,
                            postgresql_where=text("verified_at is not null")))
    id: Mapped[str] = pk("dom")
    domain: Mapped[str] = mapped_column(String(253))
    challenge: Mapped[str] = mapped_column(String(80))  # value of the TXT record
    verified_at: Mapped[datetime | None]


class SiteProof(Base, TenantRow):
    """Proof that the organisation owns a site it tests. Several organisations can own one site, such as an agency and its
    customer. See modules/environments/ownership.py."""

    __tablename__ = "site_proofs"
    __table_args__ = (UniqueConstraint("organization_id", "host"),)
    id: Mapped[str] = pk("site")
    host: Mapped[str] = mapped_column(String(253))
    challenge: Mapped[str] = mapped_column(String(80))
    method: Mapped[str] = mapped_column(String(10), default="")  # file: this host only | dns: its subdomains too
    verified_at: Mapped[datetime | None]


class SsoConnection(Base, TenantRow):
    """`secret` is the OIDC client secret, encrypted with purpose sso:<id>. The issuer never changes: subjects are
    only unique within one issuer."""

    __tablename__ = "sso_connections"
    id: Mapped[str] = pk("sso")
    name: Mapped[str] = mapped_column(String(80))
    protocol: Mapped[str] = mapped_column(String(10))  # oidc | saml
    issuer: Mapped[str] = mapped_column(Text)
    config: Mapped[dict[str, Any]] = mapped_column(default=dict)
    secret: Mapped[str | None] = mapped_column(Text)
    default_role_id: Mapped[str] = ref("roles", ondelete="RESTRICT")
    jit: Mapped[bool] = mapped_column(default=True)
    enabled: Mapped[bool] = mapped_column(default=False)
    tested_at: Mapped[datetime | None]
    last_error: Mapped[str] = mapped_column(Text, default="")


class SsoIdentity(Base, TenantRow):
    __tablename__ = "sso_identities"
    __table_args__ = (UniqueConstraint("connection_id", "subject"), UniqueConstraint("connection_id", "user_id"))
    id: Mapped[str] = pk("ssoid")
    connection_id: Mapped[str] = ref("sso_connections")
    user_id: Mapped[str] = ref("users", index=True)
    subject: Mapped[str] = mapped_column(String(500))
    last_login_at: Mapped[datetime | None]


class SsoFlow(Base, TenantRow):
    """One sign-in attempt, from the redirect to the identity provider until the session starts. Single use."""

    __tablename__ = "sso_flows"
    id: Mapped[str] = pk("ssof")
    connection_id: Mapped[str] = ref("sso_connections")
    state_hash: Mapped[str] = mapped_column(String(64), unique=True)
    browser_hash: Mapped[str] = mapped_column(String(64))  # of the cookie in the browser that started it
    secret: Mapped[str] = mapped_column(Text)  # OIDC nonce and PKCE verifier, encrypted with purpose ssoflow:<id>
    request_id: Mapped[str] = mapped_column(String(80), default="")  # SAML AuthnRequest id
    is_test: Mapped[bool] = mapped_column(default=False)
    redirect_to: Mapped[str] = mapped_column(String(500), default="/")
    started_by: Mapped[str | None] = opt("users")
    expires_at: Mapped[datetime]
    answered_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]
    claims: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))  # SAML: the checked answer, until the browser is back


class ScimToken(Base, TenantRow):
    __tablename__ = "scim_tokens"
    id: Mapped[str] = pk("scim")
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    token_hint: Mapped[str] = mapped_column(String(12))
    created_by: Mapped[str | None] = opt("users")
    last_used_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class ScimUser(Base, TenantRow):
    """What the identity provider says about a person. The account itself belongs to the person, not to the provider."""

    __tablename__ = "scim_users"
    __table_args__ = (UniqueConstraint("organization_id", "user_name"), UniqueConstraint("organization_id", "user_id"))
    id: Mapped[str] = pk("scu")
    user_id: Mapped[str] = ref("users", index=True)
    user_name: Mapped[str] = mapped_column(String(254))
    external_id: Mapped[str | None] = mapped_column(String(300), index=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    active: Mapped[bool] = mapped_column(default=True)


class ScimGroup(Base, TenantRow):
    __tablename__ = "scim_groups"
    __table_args__ = (UniqueConstraint("organization_id", "display_name"),)
    id: Mapped[str] = pk("scg")
    display_name: Mapped[str] = mapped_column(String(200))
    external_id: Mapped[str | None] = mapped_column(String(300))
    role_id: Mapped[str | None] = opt("roles")  # chosen by a person in OmniQA, never through SCIM


class ScimGroupMember(Base, TenantRow):
    __tablename__ = "scim_group_members"
    __table_args__ = (UniqueConstraint("group_id", "scim_user_id"),)
    id: Mapped[str] = pk("scgm")
    group_id: Mapped[str] = ref("scim_groups")
    scim_user_id: Mapped[str] = ref("scim_users", index=True)


class OrganizationKey(Base, TenantRow):
    """A data key wrapped by the customer's own KMS key. Retired rows stay until nothing is encrypted with them."""

    __tablename__ = "organization_keys"
    id: Mapped[str] = pk("okey")
    provider: Mapped[str] = mapped_column(String(20), default="aws_kms")
    key_ref: Mapped[str] = mapped_column(Text)  # KMS key ARN
    wrapped_key: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(default=True)


class Payment(Base, TenantRow):
    """One hosted checkout. OmniQA never sees card data."""

    __tablename__ = "payments"
    id: Mapped[str] = pk("pay")
    invoice_id: Mapped[str] = ref("invoices", index=True)
    provider: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str | None] = mapped_column(String(120), index=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(20), default="creating")  # creating | open | paid | failed | expired
    detail: Mapped[str] = mapped_column(Text, default="")
    checkout_url: Mapped[str] = mapped_column(Text, default="")
    expires_at: Mapped[datetime | None]
    paid_at: Mapped[datetime | None]


# ---------------------------------------------------------------- mobile
class MobileBuild(Base, TenantRow):
    """An uploaded APK or zipped .app. The evidence it points to is kept for as long as this row exists."""

    __tablename__ = "mobile_builds"
    __table_args__ = (UniqueConstraint("application_id", "sha256"),)
    id: Mapped[str] = pk("build")
    project_id: Mapped[str] = ref("projects", index=True)
    application_id: Mapped[str] = ref("applications")
    evidence_id: Mapped[str] = ref("evidence_assets")
    platform: Mapped[str] = mapped_column(String(10))  # android | ios
    app_id: Mapped[str] = mapped_column(String(200))  # package or bundle id
    version_name: Mapped[str] = mapped_column(String(200), default="")
    version_code: Mapped[str] = mapped_column(String(200), default="")
    min_os: Mapped[str] = mapped_column(String(200), default="")
    permissions: Mapped[list[str]] = mapped_column(default=list)
    file_name: Mapped[str] = mapped_column(String(200), default="")
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    uploaded_by: Mapped[str] = mapped_column(String(40), default="")


class MobileSettings(Base, TenantRow):
    """What an Android or iOS environment tests. Without a row: the newest build on the agent's default device."""

    __tablename__ = "mobile_settings"
    __table_args__ = (UniqueConstraint("environment_id"),)
    id: Mapped[str] = pk("mob")
    environment_id: Mapped[str] = ref("environments")
    build_id: Mapped[str | None] = opt("mobile_builds")  # null = the newest one
    installed_app_id: Mapped[str | None] = mapped_column(String(200))  # set = on the device already, no build
    device: Mapped[str | None] = mapped_column(String(200))


# ---------------------------------------------------------------- checks
class CheckSettings(Base, TenantRow):
    __tablename__ = "check_settings"
    id: Mapped[str] = pk("chk")
    project_id: Mapped[str] = ref("projects", unique=True)
    enabled: Mapped[list[str]] = mapped_column(default=list)  # database | load | rules | dependencies
    share_dependencies: Mapped[bool] = mapped_column(default=False)  # package names may go to api.osv.dev
    load: Mapped[dict[str, Any]] = mapped_column(default=dict)  # checks.schemas.LoadSettings


class DatabaseConnection(Base, TenantRow):
    """`secret` is the connection string, encrypted with purpose database:<id>. The API never returns it."""

    __tablename__ = "database_connections"
    id: Mapped[str] = pk("dbc")
    environment_id: Mapped[str] = ref("environments", unique=True)
    engine: Mapped[str] = mapped_column(String(20))
    secret: Mapped[str] = mapped_column(Text)
    tables: Mapped[list[str]] = mapped_column(default=list)
    row_limit: Mapped[int] = mapped_column(default=100_000)


class LoadApproval(Base, TenantRow):
    """A person's standing permission to send load to one address. Without a row there are no load tests."""

    __tablename__ = "load_approvals"
    id: Mapped[str] = pk("load")
    environment_id: Mapped[str] = ref("environments", unique=True)
    base_url: Mapped[str] = mapped_column(Text)
    max_users: Mapped[int]
    max_requests_per_second: Mapped[float]
    max_seconds: Mapped[int]
    approved_by: Mapped[str | None] = opt("users")


# ---------------------------------------------------------------- connections
class WebhookEndpoint(Base, TenantRow):
    """An address that another service calls: /api/v1/hooks/<id>. `secret` is encrypted with purpose webhook:<id>."""

    __tablename__ = "webhook_endpoints"
    id: Mapped[str] = pk("hook")
    kind: Mapped[str] = mapped_column(String(20))  # gitlab | bitbucket | deploy | jira | linear
    name: Mapped[str] = mapped_column(String(120), default="")
    project_id: Mapped[str | None] = ref("projects", nullable=True, index=True)
    repository_id: Mapped[str | None] = ref("repositories", nullable=True, index=True)
    environment_id: Mapped[str | None] = ref("environments", nullable=True)
    integration_id: Mapped[str | None] = ref("integrations", nullable=True, index=True)
    external_id: Mapped[str | None] = mapped_column(String(120))  # the webhook's id at the other service
    detail: Mapped[str] = mapped_column(Text, default="")  # why it could not be registered there
    secret: Mapped[str] = mapped_column(Text)
    last_received_at: Mapped[datetime | None]


class IssueLink(Base, TenantRow):
    """A finding's issue in Jira or Linear."""

    __tablename__ = "issue_links"
    __table_args__ = (UniqueConstraint("finding_id", "integration_id"),)
    id: Mapped[str] = pk("link")
    finding_id: Mapped[str] = ref("findings")
    integration_id: Mapped[str] = ref("integrations", index=True)
    external_id: Mapped[str] = mapped_column(String(80), index=True)
    key: Mapped[str] = mapped_column(String(80))
    url: Mapped[str] = mapped_column(Text)
    remote_status: Mapped[str] = mapped_column(String(120), default="")
    remote_state: Mapped[str] = mapped_column(String(20), default="open")  # open | done | declined
    finding_status: Mapped[str] = mapped_column(String(20))  # as it was when both sides were last compared
    check_remote: Mapped[bool] = mapped_column(default=False)  # a webhook said that it changed
    sync_attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    synced_at: Mapped[datetime | None]


# ---------------------------------------------------------------- code-repair
class StartConfiguration(Base, TenantRow):
    """How a person says the repository's application is started inside the repair sandbox. Holds no secret."""

    __tablename__ = "start_configurations"
    id: Mapped[str] = pk("start")
    repository_id: Mapped[str] = ref("repositories", unique=True)
    start_command: Mapped[list[str]]
    setup_commands: Mapped[list[Any]] = mapped_column(default=list)  # list of argument lists
    test_command: Mapped[list[str]] = mapped_column(default=list)  # empty = detected
    port: Mapped[int]
    ready_path: Mapped[str] = mapped_column(Text, default="/")
    environment: Mapped[dict[str, Any]] = mapped_column(default=dict)
    accounts_environment_id: Mapped[str | None] = opt("environments")  # whose test accounts the replay signs in with
    set_by: Mapped[str | None] = opt("users")


class TestDataset(Base, TenantRow):
    __test__ = False
    __tablename__ = "test_datasets"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = pk("data")
    project_id: Mapped[str] = ref("projects")
    kind: Mapped[str] = mapped_column(String(20))  # dataset | template | persona | setup | teardown
    name: Mapped[str] = mapped_column(String(60))  # used in {{data.NAME.FIELD}}
    description: Mapped[str] = mapped_column(Text, default="")
    role: Mapped[str | None] = mapped_column(String(60))  # personas only
    current_version: Mapped[int] = mapped_column(default=1)


class TestDatasetVersion(Base, TenantRow):
    """Immutable. The same version always gives the same values."""

    __test__ = False
    __tablename__ = "test_dataset_versions"
    __table_args__ = (UniqueConstraint("dataset_id", "version"),)
    id: Mapped[str] = pk("datav")
    dataset_id: Mapped[str] = ref("test_datasets")
    version: Mapped[int]
    content: Mapped[dict[str, Any]]
    seed: Mapped[int]
    author: Mapped[str] = mapped_column(String(40))


class ResetHook(Base, TenantRow):
    """The customer's own endpoint that puts an environment back into a known state. A change removes the approval."""

    __tablename__ = "reset_hooks"
    id: Mapped[str] = pk("reset")
    environment_id: Mapped[str] = ref("environments", unique=True)
    url: Mapped[str] = mapped_column(Text)
    method: Mapped[str] = mapped_column(String(10), default="POST")
    body: Mapped[Any | None] = mapped_column(JSONB)
    auth_role: Mapped[str | None] = mapped_column(String(60))
    approved_by: Mapped[str | None] = opt("users")
    approved_at: Mapped[datetime | None]
    last_job_id: Mapped[str | None] = opt("test_jobs")


class MaintenanceSuggestion(Base, TenantRow):
    """A new locator for a step that no longer finds its element. Nothing changes until a person approves it."""

    __tablename__ = "maintenance_suggestions"
    __table_args__ = (UniqueConstraint("scenario_id", "scenario_version", "step_index"),)
    id: Mapped[str] = pk("maint")
    project_id: Mapped[str] = ref("projects", index=True)
    scenario_id: Mapped[str] = ref("scenarios")
    scenario_version: Mapped[int]
    step_index: Mapped[int]
    run_id: Mapped[str | None] = opt("test_runs")
    blocked_runs: Mapped[int]
    page_route: Mapped[str] = mapped_column(Text, default="")
    old_target: Mapped[dict[str, Any]]
    new_target: Mapped[dict[str, Any] | None] = mapped_column(JSONB)  # null = no single good candidate
    score: Mapped[float] = mapped_column(Float, default=0)
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | approved | rejected | outdated
    decided_by: Mapped[str | None] = opt("users")


class OwnershipRules(Base, TenantRow):
    """Text in the style of a CODEOWNERS file. The last rule that matches decides."""

    __tablename__ = "ownership_rules"
    id: Mapped[str] = pk("own")
    project_id: Mapped[str] = ref("projects", unique=True)
    text: Mapped[str] = mapped_column(Text, default="")


# ---------------------------------------------------------------- quality intelligence
class ApplicationModel(Base, TenantRow):
    """What the application is for, one row per project. Each fact in `facts` keeps its provenance."""

    __tablename__ = "application_models"
    id: Mapped[str] = pk("appm")
    project_id: Mapped[str] = ref("projects", unique=True)
    domain: Mapped[str] = mapped_column(String(40), default="unknown")  # ecommerce saas banking booking ... unknown
    domain_confidence: Mapped[str] = mapped_column(String(10), default="low")
    domain_provenance: Mapped[str] = mapped_column(String(20), default="unverified")
    purpose: Mapped[str] = mapped_column(Text, default="")
    facts: Mapped[list[Any]] = mapped_column(default=list)  # {kind, text, provenance, basis[]}
    commit_sha: Mapped[str | None] = mapped_column(String(64))


class BusinessRule(Base, TenantRow):
    __tablename__ = "business_rules"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = pk("rule")
    project_id: Mapped[str] = ref("projects")
    feature_id: Mapped[str | None] = opt("discovered_features")
    key: Mapped[str] = mapped_column(String(300))
    statement: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(20))  # definition.type
    definition: Mapped[dict[str, Any]]  # quality.RuleDefinition
    provenance: Mapped[str] = mapped_column(String(20))  # quality.Provenance
    status: Mapped[str] = mapped_column(String(20), default="proposed")  # proposed | confirmed | rejected | outdated
    confidence: Mapped[str] = mapped_column(String(10), default="medium")
    source_refs: Mapped[list[Any]] = mapped_column(default=list)
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    conflicts: Mapped[list[str]] = mapped_column(default=list)  # ids of rules that contradict it
    decided_by: Mapped[str | None] = opt("users")
    last_checked_run_id: Mapped[str | None] = opt("test_runs")
    last_result: Mapped[str] = mapped_column(String(20), default="not_tested")  # not_tested | held | violated | blocked


class Mission(Base, TenantRow):
    """An exploration with an objective, worked on in rounds of one run."""

    __tablename__ = "missions"
    id: Mapped[str] = pk("miss")
    project_id: Mapped[str] = ref("projects", index=True)
    environment_id: Mapped[str] = ref("environments")
    run_id: Mapped[str | None] = opt("test_runs", index=True)
    objective: Mapped[str] = mapped_column(Text)
    mode: Mapped[str] = mapped_column(String(20), default="autonomous")  # autonomous | guided
    strategies: Mapped[list[str]] = mapped_column(default=list)
    personas: Mapped[list[str]] = mapped_column(default=list)
    feature_ids: Mapped[list[str]] = mapped_column(default=list)
    max_rounds: Mapped[int] = mapped_column(default=5)
    max_scenarios: Mapped[int] = mapped_column(default=40)
    status: Mapped[str] = mapped_column(String(20), default="planned")  # planned | running | finished | stopped
    stop_reason: Mapped[str] = mapped_column(Text, default="")
    summary: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_by: Mapped[str | None] = opt("users")


class MissionHypothesis(Base, TenantRow):
    __tablename__ = "mission_hypotheses"
    id: Mapped[str] = pk("hyp")
    mission_id: Mapped[str] = ref("missions", index=True)
    round: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    basis: Mapped[str] = mapped_column(Text, default="")  # why it was worth trying
    technique: Mapped[str] = mapped_column(String(40), default="")
    subject: Mapped[str] = mapped_column(String(400), default="")  # as in ExplorationMemory
    author: Mapped[str] = mapped_column(String(20), default="system")  # system | llm | user
    scenario_id: Mapped[str | None] = opt("scenarios")
    priority: Mapped[float] = mapped_column(Float, default=0)
    outcome: Mapped[str] = mapped_column(String(20), default="open")  # open | held | refuted | blocked | not_run
    finding_id: Mapped[str | None] = opt("findings")


class ExplorationMemory(Base, TenantRow):
    """What was tried before, so that the next exploration goes somewhere else."""

    __tablename__ = "exploration_memory"
    __table_args__ = (UniqueConstraint("project_id", "subject", "technique"),)
    id: Mapped[str] = pk("mem")
    project_id: Mapped[str] = ref("projects")
    subject: Mapped[str] = mapped_column(String(400))  # route, control or rule key
    technique: Mapped[str] = mapped_column(String(40))
    times: Mapped[int] = mapped_column(default=0)
    last_outcome: Mapped[str] = mapped_column(String(20), default="")
    last_run_id: Mapped[str | None] = opt("test_runs")
    commit_sha: Mapped[str | None] = mapped_column(String(64))


class Annotation(Base, TenantRow):
    """What a person says about the application: intended behaviour, a warning or a note."""

    __tablename__ = "annotations"
    id: Mapped[str] = pk("note")
    project_id: Mapped[str] = ref("projects", index=True)
    mission_id: Mapped[str | None] = opt("missions")
    finding_id: Mapped[str | None] = opt("findings")
    feature_id: Mapped[str | None] = opt("discovered_features")
    kind: Mapped[str] = mapped_column(String(20))  # intended | risk | note
    text: Mapped[str] = mapped_column(Text)
    author_id: Mapped[str | None] = opt("users")


class ProjectQuestion(Base, TenantRow):
    """What an AI agent could not know from the application or its code. It is asked once, and the answer is kept."""

    __tablename__ = "project_questions"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = pk("ques")
    project_id: Mapped[str] = ref("projects")
    feature_id: Mapped[str | None] = opt("discovered_features")
    rule_id: Mapped[str | None] = opt("business_rules")  # the rule that the answer became
    key: Mapped[str] = mapped_column(String(64))  # digest of the text
    text: Mapped[str] = mapped_column(Text)
    why: Mapped[str] = mapped_column(Text, default="")
    options: Mapped[list[str]] = mapped_column(default=list)
    status: Mapped[str] = mapped_column(String(20), default="open")  # open | answered | skipped
    answer: Mapped[str] = mapped_column(Text, default="")
    decided_by: Mapped[str | None] = opt("users")


class Walkthrough(Base, TenantRow):
    """A cognitive walkthrough of one workflow on one version of its screens."""

    __tablename__ = "walkthroughs"
    __table_args__ = (UniqueConstraint("project_id", "key"),)
    id: Mapped[str] = pk("walk")
    project_id: Mapped[str] = ref("projects")
    run_id: Mapped[str | None] = opt("test_runs")
    key: Mapped[str] = mapped_column(String(300))
    goal: Mapped[str] = mapped_column(Text)
    persona: Mapped[str] = mapped_column(String(30), default="first_time")
    steps: Mapped[list[Any]] = mapped_column(default=list)  # {screen, action, answers: [{question, answer, basis, evidence_id}]}
    author: Mapped[str] = mapped_column(String(20), default="system")  # system | llm
    content_hash: Mapped[str] = mapped_column(String(64), default="")  # unchanged screens are not reviewed again


class QualityAssessment(Base, TenantRow):
    """Computed from stored results when a run ends, and never edited."""

    __tablename__ = "quality_assessments"
    id: Mapped[str] = pk("qa")
    project_id: Mapped[str] = ref("projects", index=True)
    run_id: Mapped[str] = ref("test_runs", unique=True)
    index: Mapped[float | None] = mapped_column(Float)  # None = too little was tested for a number
    coverage: Mapped[float] = mapped_column(Float, default=0)
    dimensions: Mapped[list[Any]] = mapped_column(default=list)  # {dimension, status, score, weight, reasons[], counts{}}
    readiness: Mapped[dict[str, Any]] = mapped_column(default=dict)  # {ready, rules: [...]}
    scores: Mapped[dict[str, Any]] = mapped_column(default=dict)  # technical, business, user_experience, regression, cap, weights
    commit_sha: Mapped[str | None] = mapped_column(String(64))


class QualityPolicy(Base, TenantRow):
    __tablename__ = "quality_policies"
    id: Mapped[str] = pk("qpol")
    project_id: Mapped[str] = ref("projects", unique=True)
    weights: Mapped[dict[str, Any]] = mapped_column(default=dict)
    rules: Mapped[dict[str, Any]] = mapped_column(default=dict)


TENANT_TABLES = sorted(
    m.local_table.name for m in Base.registry.mappers if issubclass(m.class_, TenantRow)
)
APPEND_ONLY_TABLES = ["audit_events", "execution_events", "scenario_versions", "test_dataset_versions", "usage_events"]
