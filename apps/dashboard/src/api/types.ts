/** Response shapes. Names follow backend/omniqa/db/models.py and packages/contracts. */

export type Page<T> = { items: T[]; next_cursor: string | null };
type Row = { id: string; created_at: string; updated_at?: string };

export type OrgAccess = { id: string; name: string; slug: string; role: string; permissions: string[]; access: "ok" | "mfa_required" | "sso_required" };
export type Session = { method: "password" | "sso"; limited_to_organization_id: string | null; mfa: boolean; step_up_until: string | null };
export type Me = { user: { id: string; email: string; name: string; email_verified_at: string | null }; session: Session; organizations: OrgAccess[] };
export type SignedInDevice = Row & { ip: string; user_agent: string; expires_at: string; method: string; current: boolean };
export type MfaChallenge = { mfa_required: true; challenge: string; methods: ("totp" | "passkey" | "recovery_code")[] };
export type Passkey = { id: string; name: string; created_at: string; last_used_at: string | null };
export type Mfa = { enabled: boolean; totp: boolean; passkeys: Passkey[]; passkeys_available: boolean; recovery_codes_left: number };

export type Severity = "critical" | "high" | "medium" | "low" | "info";
export type Confidence = "high" | "medium" | "low";
export type EvidenceLevel = "deterministic" | "runtime" | "correlated" | "ai_interpretation";

export type Organization = Row & { name: string; slug: string; retention_days: number; settings: Record<string, unknown> };
export type Member = Row & { user_id: string; email: string; name: string; role_id: string; role: string; role_name: string };
export type Invitation = Row & { email: string; role_id: string; expires_at: string };
export type Role = Row & { key: string; name: string; permissions: string[]; built_in: boolean };
export type Domain = { id: string; domain: string; verified_at: string | null; txt_name: string; txt_value: string };
export type SsoConnection = { id: string; name: string; protocol: "oidc" | "saml"; issuer: string; enabled: boolean; jit: boolean; default_role_id: string; tested_at: string | null; last_error: string; config: { client_id?: string; trust_unverified_email?: boolean; sso_url?: string; certificates?: string[]; email_attribute?: string | null; certificate_expires_at?: string }; setup: Record<string, string> };
export type SsoIdentity = { id: string; user_id: string; email: string; subject: string; last_login_at: string | null };
export type ScimToken = { id: string; token_hint: string; created_at: string; last_used_at: string | null };
export type Scim = { base_url: string; tokens: ScimToken[]; active_users: number; groups: number };
export type ScimGroup = { id: string; name: string; members: number; role_id: string | null; role_name: string | null };
export type Autonomy = "observe" | "test" | "repair";
export type Policies = { mfa_required: boolean; sso_required: boolean; ip_allowlist: string[]; max_autonomy: Autonomy; session_hours: number | null; retention_min_days: number; retention_max_days: number; your_ip: string };
export type EncryptionKey = { available: boolean; active: boolean; key_arn: string | null; since: string | null; reencrypting: number; required_policy: string };
export type ApiKey = Row & { name: string; token_hint: string; scopes: string[]; expires_at: string | null; last_used_at: string | null; revoked_at: string | null };
export type AuditEvent = Row & { actor_type: string; actor_id: string; action: string; target_type: string; target_id: string; data: Record<string, unknown>; ip: string };
export type Workspace = Row & { name: string };

export type Project = Row & { workspace_id: string; name: string; description: string; state: string; autonomy: string; budgets: Record<string, number>; quality_gate: Record<string, unknown>; exclude_patterns: string[]; archived_at: string | null };
export type Integration = Row & { kind: string; name: string; state: string; state_detail: string; auth: "oauth" | "token" | null; access: "read" | "write" | null; base_url: string | null };
export type RepositoryWebhook = { installed: boolean; detail: string; url: string; secret: string | null; events: string[]; last_received_at: string | null };
export type DeploymentTrigger = Row & { name: string; environment_id: string; repository_id: string | null; url: string; last_received_at: string | null };
export type Tracker = Row & { kind: "jira" | "linear"; name: string; state: string; state_detail: string; default_project: string | null; sync: boolean; webhook_url: string | null; webhook_detail: string; webhook_last_received_at: string | null };
export type TrackerProject = { id: string; name: string };
export type Issue = Row & { finding_id: string; integration_id: string; key: string; url: string; remote_status: string; remote_state: "open" | "done" | "declined"; last_error: string; synced_at: string | null };
export type Delivery = Row & { event: string; status: string; attempts: number; last_error: string };
export type Agent = Row & { name: string; online: boolean; version: string; operations: string[]; local_paths: string[]; last_seen_at: string | null; revoked_at: string | null };
export type Repository = Row & { project_id: string; provider: "github" | "gitlab" | "bitbucket" | "git" | "local"; full_name: string; default_branch: string; integration_id: string | null; agent_id: string | null; state: string; state_detail: string };
export type Environment = Row & { project_id: string; name: string; base_url: string; application_id: string | null; allowed_hosts: string[]; allowed_apps: string[]; is_production: boolean; allow_destructive: boolean; allow_security_active: boolean; agent_id: string | null; openapi_url: string | null; state: string; state_detail: string };
export type Ownership = { needed: boolean; proven: boolean; host: string; method: string; verified_at: string | null; file_url: string; txt_name: string; value: string };
/** What a run is doing right now. `frame` is null when nothing is newer than what was asked for. */
export type Live = {
  jobs: { job_id: string; operation: string; control: boolean }[]; job_id: string | null; number: number; held: "you" | "someone" | null;
  frame: { mime_type: string; data: string | null; width: number; height: number; url: string; control: boolean } | null;
};
export type TestAccount = Row & { role: string; login: Record<string, unknown> };

export type Feature = Row & { key: string; name: string; description: string; sources: string[]; confidence: Confidence; status: string; review: "pending" | "approved" | "excluded" | "merged"; merged_into_id: string | null; parent_id: string | null; roles: string[]; risk: Severity; last_observed_at: string | null };
export type GraphNode = { id: string; kind: string; key: string; label: string; origin: string; confidence: Confidence; status: string; commit_sha: string | null; application_version: string | null; evidence_id: string | null; data: Record<string, unknown>; last_observed_at: string | null };
export type GraphEdge = { id: string; from_id: string; to_id: string; kind: string; origin: string; confidence: Confidence; status: string; evidence_id: string | null };
export type Graph = { nodes: GraphNode[]; edges: GraphEdge[]; truncated?: boolean };
/** Four separate measurements. Never combine them into one number. */
export type Coverage = {
  features: { total: number; seen_running: number; with_scenarios: number; exercised: number };
  scenarios: { total: number; executed: number };
  controls: { discovered: number; explored: number };
  source_routes: { total: number; seen_running: number };
  last_discovery_at: string | null;
  stop_reason: string;
  not_exercised: { id: string; name: string; status: string }[];
};

export type Scenario = Row & { project_id: string; feature_id: string | null; key: string; title: string; category: string; risk: Severity; priority: number; adapter: string; origin: "generated" | "llm" | "manual" | "imported"; state: "draft" | "approved" | "disabled" | "archived"; quarantined: boolean; current_version: number; spec?: ScenarioSpec };
export type ScenarioVersion = Row & { version: number; author: string; spec: ScenarioSpec };
export type Target = { role?: string | null; name?: string | null; test_id?: string | null; label?: string | null; css?: string | null; text?: string | null; x?: number | null; y?: number | null; description?: string };
export type Action = { action: string; target?: Target | null; [k: string]: unknown };
export type Assertion = { kind: string; description?: string; target?: Target | null; value?: unknown; op?: string; number?: number | null; one_of?: number[] | null; expression?: string | null; severity_if_failed?: Severity; oracle?: "specified" | "universal" | "heuristic"; [k: string]: unknown };
export type Step = { title: string; do: Action; assertions?: Assertion[]; optional?: boolean };
export type ScenarioSpec = { schema_version?: string; key: string; title: string; objective?: string; feature_key?: string | null; category: string; risk?: Severity; priority?: number; adapter: string; user_role?: string | null; preconditions?: string[]; test_data?: Record<string, string>; mutates_state?: boolean; destructive?: boolean; steps: Step[]; cleanup?: Step[]; expected_results?: string[]; evidence_requirements?: string[] };

export type Run = Row & { project_id: string; environment_id: string; kind: string; trigger: string; status: string; status_detail: string; commit_sha: string | null; branch: string | null; pull_request: number | null; application_version: string | null; trace_id: string; summary: RunSummary; gate: Gate; needs_approval: boolean; config: Record<string, unknown>; pause_requested: boolean; cancel_requested: boolean; started_at: string | null; finished_at: string | null };
export type Counts = { passed: number; failed: number; flaky: number; blocked: number; skipped: number; cancelled: number; total: number; evaluated: number; not_evaluated: number };
export type Ratio = { covered: number; total: number; percent: number | null; note?: string; not_requested?: string[] };
export type RunSummary = { executions?: Counts; findings?: { seen: number; new: number; open_by_severity: Record<Severity, number> }; coverage?: { features: Ratio; scenarios: Ratio; execution: Ratio; source: Ratio }; problems?: string[]; checks?: Record<string, unknown>; compatibility?: Record<string, { passed: number; failed: number; not_evaluated: number }>; [k: string]: unknown };
export type Gate = { passed?: boolean | null; rules?: { key: string; description: string; passed: boolean; detail: string }[] };
export type GatePolicy = { critical_scenarios_pass: boolean; no_open_critical_findings: boolean; no_new_high_security_findings: boolean; api_contract_tests_pass: boolean; no_regressions: boolean; require_complete_run: boolean; max_open_high_findings: number | null; min_feature_coverage_percent: number | null; environment_id: string | null; triggers: { pull_request: boolean; commit: boolean; deployment: boolean; fork_pull_request: boolean } };
export type RunEvent = { id: number | string; type: string; message: string; data: Record<string, unknown>; at: string; job_id?: string | null };
export type AssertionResult = { step_index: number; assertion: Assertion; passed: boolean | null; expected: string; actual: string; evidence_level: EvidenceLevel };
export type ScenarioResult = { status: string; summary: string; steps: { index: number; title: string; status: string; error: string | null; duration_ms: number; url: string | null; screenshot_evidence_id: string | null }[]; assertions: AssertionResult[]; console_errors: string[]; environment: Record<string, string> };
export type Execution = { id: string; run_id?: string; scenario_id: string; scenario_title: string; category: string; risk: Severity; quarantined: boolean; purpose: string; attempt: number; status: string; flaky: boolean; failure_classification: string | null; result: ScenarioResult | null; started_at: string | null; finished_at: string | null };
export type Evidence = Row & { run_id: string | null; scenario_execution_id: string | null; type: string; label: string; sha256: string; mime_type: string; size: number; redaction_status: string; derived_from_id: string | null; expires_at: string | null };

export type EvidenceRef = Pick<Evidence, "id" | "type" | "label" | "mime_type" | "run_id" | "created_at">;

export type SourceRef = { path: string; line_start?: number; line_end?: number | null; symbol?: string | null; excerpt?: string | null; reason?: string; confidence?: Confidence };
export type Question = Row & { project_id: string; rule_id: string | null; text: string; why: string; options: string[]; status: string; answer: string };
export type BusinessRule = Row & { kind: string; statement: string; provenance: string; status: string; confidence: Confidence; source_refs: { kind?: string; path?: string; line_start?: number; basis?: string }[]; conflicts: string[]; last_result: string };
export type Annotation = { id: string; kind: string; text: string; finding_id: string | null; author_id: string | null };
export type FindingReview = { leaning: "defect" | "not_a_defect" | "unclear"; reason: string; tried: string[]; confidence: Confidence; cause: string; source_refs: SourceRef[]; run_id: string | null; at: string };
export type Finding = Row & { project_id: string; environment_id: string | null; feature_id: string | null; scenario_id: string | null; first_run_id: string | null; last_run_id: string | null; title: string; description: string; classification: string; severity: Severity; confidence: Confidence; evidence_level: EvidenceLevel; status: string; dismiss_reason: string; page_url: string; expected: string; actual: string; reproduction: unknown[]; reproduced_count: number; attempted_count: number; source_refs: SourceRef[]; root_cause: { text?: string; evidence_level?: EvidenceLevel; confidence?: Confidence; basis?: string[]; hypothesis?: { text: string; confidence: Confidence; suspects: { path: string; line: number; reason: string }[] } }; remediation: string; assignee_id: string | null; application_version: string | null; commit_sha: string | null; evidence?: EvidenceRef[]; repair_proposal_ids?: string[]; agent_leaning?: string; verification?: { verdict?: string; reviews?: FindingReview[] } };
export type SuiteOutcome = { passed?: number; failed?: number; failures?: string[]; exit_code?: number } | null;
export type OriginalFailure = "fixed" | "still_fails" | "broken" | "not_shown" | "not_repeated";
export type RepairExecution = Row & { ok: boolean | null; result: { patch_applied?: boolean; baseline?: SuiteOutcome; patched?: SuiteOutcome; new_failures?: string[]; fixed?: string[]; sandbox?: string; error?: string | null; reason?: string; original_failure?: OriginalFailure } };
export type Repair = Row & { project_id: string; finding_id: string; repository_id: string; base_commit: string; status: string; strategy: string; patch: string; suggested_test?: { path: string; content: string; explanation: string; added: boolean } | null; author: string; warnings: { rule: string; message: string; path: string; line: string; blocking: boolean }[]; confidence: Confidence; branch: string | null; pull_request_url: string | null; verifications?: RepairExecution[] };

export type Report = Row & { run_id: string | null; kind: string };
export type RunReport = {
  run: { id: string; kind: string; status: string; project: string; environment: string; base_url: string; branch: string | null; commit_sha: string | null; application_version: string | null; started_at: string | null; finished_at: string | null };
  summary: RunSummary; gate: Gate;
  executions: { id: string; scenario_id: string; title: string; category: string; priority: number; status: string; flaky: boolean; quarantined: boolean; failure_classification: string | null; summary: string; duration_seconds: number | null }[];
  findings: (Finding & { evidence_ids: string[] })[];
  regression: { baseline_run_id: string | null; newly_failing: string[]; newly_passing: string[]; still_failing: string[] } | null;
  untested_features: { id: string; name: string; status: string }[];
  limits: string;
};
export type TrendPoint = { run_id: string; finished_at: string; status: string; branch: string | null; commit_sha: string | null; executions: Partial<Counts>; gate_passed: boolean | null };
export type UsageMeter = { meter: string; used: number; limit: number | null; remaining: number | null };
export type Usage = { period_start: string; period_end: string; plan: string; meters: UsageMeter[]; overage_inr: number; spending_cap_inr: number | null; counts: Record<string, number>; count_limits: Record<string, number | null> };
export type Subscription = { plan: string; status: string; period_end: string | null; spending_cap_inr: number | null; next_plan: string | null; change_at: string | null; past_due_since: string | null; payment_provider: string | null };
export type Plan = { key: string; name: string; price_inr: number | null; limits: Record<string, number | null>; features: string[] };
export type NotificationTarget = Row & { kind: string; name: string; state: string; events: string[]; recipients: string[]; host: string | null };
export type ProjectOverviewData = { features_by_status: Record<string, number>; features_without_scenarios: number; scenarios_by_state: Record<string, number>; open_findings_by_severity: Partial<Record<Severity, number>>; confirmed_open_findings: number; environments: Brief[]; repositories: Brief[]; recent_commits: { repository_id: string; commit_sha: string | null; branch: string | null; created_at: string }[] };
type Brief = { id: string; name: string; state: string; state_detail: string };
export type Invoice = Row & { period_start: string; period_end: string; amount_paise: number; status: string; kind: string; due_at: string | null; paid_at: string | null };
export type Schedule = Row & { project_id: string; environment_id: string; name: string; cron: string; enabled: boolean };

export type CheckKey = "database" | "load" | "rules" | "dependencies";
export type LoadRequest = { method: string; path: string; json_body?: unknown; weight: number };
export type LoadSettings = { profile: string; requests: LoadRequest[]; role: string | null; users: number; seconds: number; thresholds: { p95_ms: number | null; error_rate: number | null; min_rps: number | null } };
export type Checks = { checks: { key: CheckKey; name: string; description: string; enabled: boolean; ready: boolean | null; reason: string }[]; share_dependencies: boolean; load: LoadSettings };
export type DatabaseConnection = { id: string; engine: string; tables: string[]; row_limit: number; updated_at: string };
export type LoadApproval = { max_users: number; max_requests_per_second: number; max_seconds: number; base_url: string; valid: boolean; approved_by: string | null; updated_at: string };
export type CheckResult = { check: CheckKey; status: string; reason: string; findings: number; metrics: Record<string, unknown>; evidence_ids: string[] };
export type LoadSeries = { requests: number; errors: number; error_rate: number; requests_per_second: number | null; p50_ms: number | null; p95_ms: number | null; p99_ms: number | null; statuses: Record<string, number> };

export type VisualCandidate = { evidence_id: string; url: string; view: string; component: string | null; role: string | null; status: "new" | "same" | "changed" | "approved"; baseline_evidence_id: string | null; diff_evidence_id: string | null };
export type VisualBaseline = { id: string; environment_id: string; url: string; view: string; evidence_id: string; approved_by: string | null; updated_at: string };
export type ImportResult = { scenario_ids: string[]; unchanged: number; skipped: { name: string; reason: string }[] };
export type Estimate = { basis: "past_runs" | "budget"; runs: number; explanation: string; meters: { meter: string; typical: number | null; high: number; remaining: number | null }[]; typical_cost_inr: number | null; high_cost_inr: number; exceeded: string[] };

export type Basis = "measured" | "inferred";
export type ReportDocument = {
  kind: string; title: string; generated_at: string; period: { from: string; to: string };
  sections: { key: string; title: string; basis: Basis; note: string; figures: { key: string; label: string; value: unknown; unit: string; basis: Basis; note: string }[]; columns: { key: string; label: string }[]; rows: Record<string, unknown>[]; total: number | null; truncated: boolean }[];
  limits: string[];
};
export type WeekSummary = { week: string; from: string; to: string; projects: { id: string; name: string; runs: number; gate_passed: number; gate_failed: number; tests_passed: number; tests_evaluated: number; pass_percent: number | null; previous_pass_percent: number | null; scenarios_newly_failing: number; new_findings: number; verified_fixed: number; open_findings: Record<string, number>; repairs_merged: number }[] };
export type Checkout = { payment_id: string; checkout_url: string };
export type Payment = { id: string; invoice_id: string; provider: string; amount_paise: number; status: "creating" | "open" | "paid" | "failed" | "expired"; paid_at: string | null; detail: string };

export type StartConfiguration = { start_command: string[]; port: number; ready_path: string; setup_commands: string[][]; test_command: string[]; environment: Record<string, string>; accounts_environment_id: string | null; updated_at: string };
export type DatasetKind = "dataset" | "template" | "persona" | "setup" | "teardown";
export type DatasetContent = { rows?: Record<string, unknown>[]; fields?: Record<string, unknown> | null; count?: number; steps?: Step[] };
export type Dataset = Row & { kind: DatasetKind; name: string; description: string; role: string | null; current_version: number };
export type DatasetDetail = Dataset & { content: DatasetContent; seed: number; rows: Record<string, unknown>[]; used_by: { id: string; title: string }[] };
export type DatasetVersion = { version: number; content: DatasetContent; seed: number; author: string; created_at: string };
export type ResetHook = { url: string; method: string; body: Record<string, unknown> | null; auth_role: string | null; approved_by: string | null; approved_at: string | null; last_status: string | null; last_detail: string };
export type Suggestion = Row & { scenario: { id: string; title: string }; step_index: number; run_id: string | null; blocked_runs: number; page_route: string; old_target: Target; new_target: Target | null; score: number; reason: string; status: "pending" | "approved" | "rejected" | "outdated" };
export type OwnedScenario = { id: string; title: string; owners: string[]; source: "scenario" | "rule" | "none"; line: number | null };

export type Application = Row & { project_id: string; name: string; kind: string };
export type MobileBuild = Row & { application_id: string; platform: string; app_id: string; version_name: string; version_code: string; min_os: string; permissions: string[]; file_name: string; size: number; sha256: string };
export type MobileSettings = { environment_id: string; platform: string; build_id: string | null; installed_app_id: string | null; device: string | null; app_id: string | null; version: string; problem: string | null };
