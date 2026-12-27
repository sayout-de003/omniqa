/** Response shapes. Names follow backend/omniqa/db/models.py and packages/contracts. */

export type Page<T> = { items: T[]; next_cursor: string | null };
type Row = { id: string; created_at: string; updated_at?: string };

export type OrgAccess = { id: string; name: string; slug: string; role: string; permissions: string[] };
export type Me = { user: { id: string; email: string; name: string; email_verified_at: string | null }; organizations: OrgAccess[] };

export type Severity = "critical" | "high" | "medium" | "low" | "info";
export type Confidence = "high" | "medium" | "low";
export type EvidenceLevel = "deterministic" | "runtime" | "correlated" | "ai_interpretation";

export type Organization = Row & { name: string; slug: string; retention_days: number; settings: Record<string, unknown> };
export type Member = Row & { user_id: string; email: string; name: string; role_id: string; role: string; role_name: string };
export type Invitation = Row & { email: string; role_id: string; expires_at: string };
export type Role = Row & { key: string; name: string; permissions: string[]; built_in: boolean };
export type ApiKey = Row & { name: string; token_hint: string; scopes: string[]; expires_at: string | null; last_used_at: string | null; revoked_at: string | null };
export type AuditEvent = Row & { actor_type: string; actor_id: string; action: string; target_type: string; target_id: string; data: Record<string, unknown>; ip: string };
export type Workspace = Row & { name: string };

export type Project = Row & { workspace_id: string; name: string; description: string; state: string; autonomy: string; budgets: Record<string, number>; quality_gate: Record<string, unknown>; exclude_patterns: string[]; archived_at: string | null };
export type Integration = Row & { kind: string; name: string; state: string; state_detail: string; config: Record<string, unknown> };
export type Agent = Row & { name: string; online: boolean; version: string; operations: string[]; local_paths: string[]; last_seen_at: string | null; revoked_at: string | null };
export type Repository = Row & { project_id: string; provider: "github" | "git" | "local"; full_name: string; default_branch: string; agent_id: string | null; state: string; state_detail: string };
export type Environment = Row & { project_id: string; name: string; base_url: string; allowed_hosts: string[]; is_production: boolean; allow_destructive: boolean; allow_security_active: boolean; agent_id: string | null; openapi_url: string | null; state: string; state_detail: string };
export type TestAccount = Row & { role: string; login: Record<string, unknown> };

export type Feature = Row & { key: string; name: string; description: string; sources: string[]; confidence: Confidence; status: string; review: "pending" | "approved" | "excluded" | "merged"; merged_into_id: string | null; roles: string[]; risk: Severity; last_observed_at: string | null };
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

export type Scenario = Row & { project_id: string; feature_id: string | null; key: string; title: string; category: string; risk: Severity; priority: number; adapter: string; origin: "generated" | "llm" | "manual"; state: "draft" | "approved" | "disabled" | "archived"; quarantined: boolean; current_version: number; spec?: ScenarioSpec };
export type ScenarioVersion = Row & { version: number; author: string; spec: ScenarioSpec };
export type Target = { role?: string | null; name?: string | null; test_id?: string | null; label?: string | null; css?: string | null; text?: string | null; x?: number | null; y?: number | null; description?: string };
export type Action = { action: string; target?: Target | null; [k: string]: unknown };
export type Assertion = { kind: string; description?: string; target?: Target | null; value?: unknown; op?: string; number?: number | null; one_of?: number[] | null; expression?: string | null; severity_if_failed?: Severity; oracle?: "specified" | "universal" | "heuristic"; [k: string]: unknown };
export type Step = { title: string; do: Action; assertions?: Assertion[]; optional?: boolean };
export type ScenarioSpec = { schema_version?: string; key: string; title: string; objective?: string; feature_key?: string | null; category: string; risk?: Severity; priority?: number; adapter: string; user_role?: string | null; preconditions?: string[]; test_data?: Record<string, string>; mutates_state?: boolean; destructive?: boolean; steps: Step[]; cleanup?: Step[]; expected_results?: string[]; evidence_requirements?: string[] };

export type Run = Row & { project_id: string; environment_id: string; kind: string; trigger: string; status: string; status_detail: string; commit_sha: string | null; branch: string | null; pull_request: number | null; application_version: string | null; trace_id: string; summary: RunSummary; gate: Gate; needs_approval: boolean; config: Record<string, unknown>; pause_requested: boolean; cancel_requested: boolean; started_at: string | null; finished_at: string | null };
export type Counts = { passed: number; failed: number; flaky: number; blocked: number; skipped: number; cancelled: number; total: number; evaluated: number; not_evaluated: number };
export type Ratio = { covered: number; total: number; percent: number | null; note?: string; not_requested?: string[] };
export type RunSummary = { executions?: Counts; findings?: { seen: number; new: number; open_by_severity: Record<Severity, number> }; coverage?: { features: Ratio; scenarios: Ratio; execution: Ratio; source: Ratio }; problems?: string[]; [k: string]: unknown };
export type Gate = { passed?: boolean | null; rules?: { key: string; description: string; passed: boolean; detail: string }[] };
export type GatePolicy = { critical_scenarios_pass: boolean; no_open_critical_findings: boolean; no_new_high_security_findings: boolean; api_contract_tests_pass: boolean; no_regressions: boolean; require_complete_run: boolean; max_open_high_findings: number | null; min_feature_coverage_percent: number | null; environment_id: string | null; triggers: { pull_request: boolean; commit: boolean } };
export type RunEvent = { id: number | string; type: string; message: string; data: Record<string, unknown>; at: string; job_id?: string | null };
export type AssertionResult = { step_index: number; assertion: Assertion; passed: boolean | null; expected: string; actual: string; evidence_level: EvidenceLevel };
export type ScenarioResult = { status: string; summary: string; steps: { index: number; title: string; status: string; error: string | null; duration_ms: number; url: string | null; screenshot_evidence_id: string | null }[]; assertions: AssertionResult[]; console_errors: string[]; environment: Record<string, string> };
export type Execution = { id: string; run_id?: string; scenario_id: string; scenario_title: string; category: string; risk: Severity; quarantined: boolean; purpose: string; attempt: number; status: string; flaky: boolean; failure_classification: string | null; result: ScenarioResult | null; started_at: string | null; finished_at: string | null };
export type Evidence = Row & { run_id: string | null; scenario_execution_id: string | null; type: string; label: string; sha256: string; mime_type: string; size: number; redaction_status: string; derived_from_id: string | null; expires_at: string | null };

export type EvidenceRef = Pick<Evidence, "id" | "type" | "label" | "mime_type" | "run_id" | "created_at">;

export type SourceRef = { path: string; line_start?: number; line_end?: number | null; symbol?: string | null; excerpt?: string | null; reason?: string; confidence?: Confidence };
export type Finding = Row & { project_id: string; environment_id: string | null; feature_id: string | null; scenario_id: string | null; first_run_id: string | null; last_run_id: string | null; title: string; description: string; classification: string; severity: Severity; confidence: Confidence; evidence_level: EvidenceLevel; status: string; dismiss_reason: string; page_url: string; expected: string; actual: string; reproduction: unknown[]; reproduced_count: number; attempted_count: number; source_refs: SourceRef[]; root_cause: { text?: string; evidence_level?: EvidenceLevel; confidence?: Confidence; basis?: string[]; hypothesis?: { text: string; confidence: Confidence; suspects: { path: string; line: number; reason: string }[] } }; remediation: string; assignee_id: string | null; application_version: string | null; commit_sha: string | null; evidence?: EvidenceRef[]; repair_proposal_ids?: string[] };
export type SuiteOutcome = { passed?: number; failed?: number; failures?: string[]; exit_code?: number } | null;
export type RepairExecution = Row & { ok: boolean | null; result: { patch_applied?: boolean; baseline?: SuiteOutcome; patched?: SuiteOutcome; new_failures?: string[]; fixed?: string[]; sandbox?: string; error?: string | null } };
export type Repair = Row & { project_id: string; finding_id: string; repository_id: string; base_commit: string; status: string; strategy: string; patch: string; author: string; warnings: { rule: string; message: string; path: string; line: string; blocking: boolean }[]; confidence: Confidence; branch: string | null; pull_request_url: string | null; verifications?: RepairExecution[] };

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
export type Subscription = { plan: string; status: string; spending_cap_inr: number | null };
export type Plan = { key: string; name: string; price_inr: number | null; limits: Record<string, number | null>; features: string[] };
export type NotificationTarget = Row & { kind: string; name: string; state: string; events: string[]; recipients: string[]; host: string | null };
export type ProjectOverviewData = { features_by_status: Record<string, number>; features_without_scenarios: number; scenarios_by_state: Record<string, number>; open_findings_by_severity: Partial<Record<Severity, number>>; confirmed_open_findings: number; environments: Brief[]; repositories: Brief[]; recent_commits: { repository_id: string; commit_sha: string | null; branch: string | null; created_at: string }[] };
type Brief = { id: string; name: string; state: string; state_detail: string };
export type Invoice = Row & { period_start: string; period_end: string; amount_paise: number; status: string };
export type Schedule = Row & { project_id: string; environment_id: string; name: string; cron: string; enabled: boolean };
