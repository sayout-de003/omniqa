# Module interfaces and ownership

Work only inside the paths you own. If you need a change elsewhere, make the smallest additive edit and mention it in
your final report. Do not edit `packages/contracts`, `backend/omniqa/db/models.py` or `core/` unless something is
wrong there; then fix it and say so.

## Rules

- **Never run anything heavy on this Mac.** No servers, databases, browsers, test suites, `npm install` or builds.
  Allowed: editing files, `.venv/bin/ruff check <your files>`, `python3 -m py_compile`. Tests run in GitHub Actions after
  the lead pushes. Do not commit or push; the lead does that.
- Handlers are plain `def`. Use `Annotated[Ctx, Depends(require("perm"))]`, `ctx.get(Model, id)`, `paginate(...)`,
  `ctx.audit(...)` for every write, and the errors in `core/errors.py`. Response bodies are Pydantic models.
- A module is `backend/omniqa/modules/<name>/{router,service,schemas}.py`. Routers are discovered automatically: export
  `router` (/api/v1) and/or `internal_router` (/internal/v1). Services take a `Session` first and never commit.
- Services call other modules only through the functions below. Import them inside the function that needs them.
- No mocks or placeholder behaviour in product code. If something is out of scope, return a clear `Unavailable` error.
- Tests: `tests/{unit,integration,security}/test_<area>_*.py`. Integration tests use the `client` and `make_org`
  fixtures. Cover the failure and cross-tenant cases, not only the good path. Mock only external networks.
- Text for users is plain, short English. Python 3.12, 110 columns, comments only where the reason is not obvious.

## Owners

| Owner | Paths |
| --- | --- |
| identity | modules: auth, organizations, members, workspaces, projects, applications, environments, integrations, api_keys, audit, usage, billing, notifications; docs/security |
| execution-control | modules: jobs, evidence, test_runs, schedules, reporting, ci; workflows/; docs/runbooks |
| intelligence | modules: knowledge_graph, features, scenarios, defect_intelligence, repair, regression; agents/; adapters/llm |
| web-worker | workers/omniqa_worker except repo/ and desktop/; apps/cli |
| repo-worker | workers/omniqa_worker/repo, workers/omniqa_worker/sandbox; adapters/github |
| desktop-worker | workers/desktop, workers/omniqa_worker/desktop |
| dashboard | apps/dashboard |
| sample-app | samples/buggyshop, tests/acceptance, infrastructure/ |

## Cross-module functions

    # usage/service.py (identity)
    record_usage(db, *, organization_id, project_id, run_id, meter: str, quantity: float, idempotency_key: str) -> None
    check_run_allowed(db, *, organization_id, project_id) -> None        # raises LimitExceeded
    remaining_budget(db, *, organization_id, project_id) -> dict[str, float | None]   # by meter, None = no limit
    # meters: browser_seconds desktop_seconds api_requests analysis_seconds sandbox_seconds llm_input_tokens
    #         llm_output_tokens evidence_bytes video_seconds load_requests
    # notifications/service.py (identity)
    notify(db, *, organization_id, event: str, title: str, body: str, url: str, data: dict) -> None   # queues deliveries
    deliver_pending(db, limit=50) -> int                                  # called by a Temporal schedule
    # environments/service.py (identity)
    resolve_accounts(db, environment_id, roles: list[str]) -> list[protocol.Account]       # decrypts; audit the access
    # integrations/service.py (identity)
    repository_source(db, repository_id, *, commit_sha=None, branch=None) -> RepositorySource   # with a short-lived token

    # jobs/service.py (execution-control)
    enqueue(db, *, organization_id, project_id, run_id, environment_id, operation, input: BaseModel, idempotency_key,
            account_roles=(), application_version=None, agent_id=None) -> TestJob    # builds JobPolicy from project + environment
    # evidence/service.py (execution-control)
    read_bytes(db, evidence_id) -> bytes          # verifies SHA-256
    store(db, *, project_id, run_id, type, data: bytes, mime_type, label="", scenario_execution_id=None, extra=None) -> EvidenceAsset
    # test_runs/service.py (execution-control)
    create_run(db, *, organization_id, project_id, environment_id, kind="full", trigger="manual", config=None,
               repository_id=None, commit_sha=None, branch=None, pull_request=None, created_by=None, idempotency_key=None) -> TestRun
    start_workflow(run: TestRun) -> None          # after commit
    emit(db, run_id, type, message, data=None) -> None

    # intelligence; called by workflow activities, every one idempotent
    knowledge_graph.service.ingest_analysis(db, run_id: str | None, snapshot_id, bundle: AnalysisBundle) -> None
    knowledge_graph.service.ingest_discovery(db, run_id, bundle: DiscoveryBundle) -> None
    scenarios.service.generate_for_run(db, run_id) -> list[str]           # ids of new or updated scenarios
    scenarios.service.select_for_run(db, run_id) -> list[str]             # scenario version ids to execute, by priority
    defect_intelligence.service.process_observations(db, run_id, observations: list[Observation]) -> list[str]   # finding ids
    defect_intelligence.service.failures_to_reproduce(db, run_id) -> list[str]     # scenario execution ids
    defect_intelligence.service.investigate(db, run_id) -> list[str]      # after reproduction: classify, correlate, dedupe
    regression.service.compare(db, run_id) -> RegressionResult | None
    repair.service.on_verify_finished(db, proposal_id, result: RepairVerifyResult) -> None

    # adapters/github.py (repo-worker): httpx client, no code execution
    GitHubApp().installation_token(installation_id, repositories=None, permissions=None) -> str
    list_repositories(token) / create_branch_with_patch(token, full_name, base_sha, branch, files: dict[str, str | None], message)
    open_pull_request(token, full_name, head, base, title, body) / create_check_run(...) / upsert_pr_comment(...)
    verify_webhook(secret, body: bytes, signature: str) -> bool

    # workers/omniqa_worker/runtime.py (web-worker)
    HANDLERS: dict[Operation, Callable[[JobContext], dict]]               # a handler returns JobResult.output
    class JobContext: job, input, accounts, policy; event(type, message, **data); upload(meta fields, data: bytes) -> str;
        download(evidence_id) -> bytes; check_cancelled(); usage: dict[str, float]; workdir: Path; proxy_url: str
    # repo-worker:     repo/handler.py: analyze(ctx) -> dict, sandbox/handler.py: verify_repair(ctx) -> dict
    # desktop-worker:  desktop/handler.py: execute_scenario(ctx) -> dict

## Run pipeline (`QARunWorkflow`)

queued -> analyzing (repository.analyze, ingest_analysis; skipped without a repository) -> discovering (browser.discover,
ingest_discovery, process_observations) -> planning (generate_for_run, select_for_run) -> running (one job per scenario
version, bounded concurrency; one browser.audit job) -> investigating (failures_to_reproduce, a `reproduce` execution for
each, investigate, regression.compare) -> report, quality gate, notifications -> completed | partial | failed | cancelled.
`kind=discovery` stops after planning. `kind=regression` skips discovery. Any blocked scenario or unfinished phase makes
the run `partial`, never `completed`.

## Phase 2: ownership and hooks

The rules at the top still hold: nothing heavy on this Mac, no `npm install`, no commits, no pushes, no agents of your own.
Contracts for this phase are already in `packages/contracts` (new operations, steps, inputs, `LeasedJob.secrets`).
Edit files that another owner also edits in small, exact replacements, and re-read them right before the edit.

| Owner | Scope |
| --- | --- |
| web-plus | `workers/omniqa_worker/{browser,api_engine*,scenario_runner,http_client}`: new steps and checks, keyboard-only and focus checks, component comparison, guided and targeted exploration, GraphQL, OpenAPI-based fuzzing, imported collections; the matching generators in `modules/scenarios` |
| checks | `modules/checks` (new), `workers/omniqa_worker/{database,load,scan}`: database checks, load tests, static rules and vulnerable dependencies |
| mobile | `workers/omniqa_worker/mobile`, `modules/mobile` (new; builds and devices), `.github/workflows/mobile.yml`, `samples/mobile` |
| connections | GitLab and Bitbucket adapters, Teams, Jira, Linear, weekly summary, forks, merge tracking, CI templates in `integrations/ci` |
| enterprise | `modules/{sso,scim,mfa}` (new), IP rules, master key rotation, payment providers, cost estimate (`modules/usage`, `modules/billing`) |
| code-repair | `workers/omniqa_worker/{repo,sandbox}`, `modules/{repair,regression,test_data}`: routes and models for Java, Go, Rust, PHP and C#, data flow, replay on the patch, datasets and personas, maintenance suggestions |
| operations | PDF and organization reports, OpenTelemetry, metrics, backup and restore, deployment checks in CI, repair-sandbox deployment, `infrastructure/`, `docs/runbooks` |
| lead | `packages/contracts`, benchmark, `docs/IMPLEMENTATION_ROADMAP.md`, all pushes. The dashboard follows when the APIs exist |

- **New tables:** add the class to `db/models.py` above `TENANT_TABLES`, under a comment with your owner name, derived from
  `TenantRow`. The first migration builds from the models; do not write a second one.
- **Settings:** add to `core/config.py`, `.env.example` and `infrastructure/docker/docker-compose.yml` together.
  A setting or option that no code uses must not exist.
- **Dependencies:** add to `pyproject.toml` with a lower bound and list the exact version in your report. The lead updates
  `infrastructure/constraints.txt`. Check the licence; no GPL or AGPL code in the product. External tools run as
  separate processes with a pinned version.
- **Checks in a run:** `checks.service.plan_checks(db, run) -> list[str]` returns ids of queued jobs for the project's
  enabled checks. `enqueue_audits` adds them; `ingest_audits` stores their `observations` and `metrics`. Owner: checks.
  A new observation kind needs an entry in `defect_intelligence/classify.py`.
- **Job secrets:** `jobs.service` fills `LeasedJob.secrets` at lease time, only for the operation that needs them, and
  audits it. They are never in the payload, a log or evidence. Owner: checks.
- **Mobile scenarios** use `ScenarioSpec.adapter` `android` or `ios`; `OPERATION` in `workflows/activities.py` maps both to
  `mobile.execute_scenario`. Owner: mobile.
- **Live services** (payment, identity provider, GitLab, a device) are not available. Build against the documented API,
  test with a local stand-in, and say in your report what was not tried live. Never present a stand-in as the feature.

## Phase 3: quality intelligence

Goal: from "does it work" to "does it do what the business meant, and can a person use it". This layer sits on top of the
existing pipeline and changes none of its guarantees:

1. **Hypothesis, scenario, execution, evidence, reproduction, verification, finding.** Nothing skips a step. A model or a
   heuristic proposes; only a deterministic check in a worker that fails twice can confirm.
2. **Every fact has a provenance** (`quality.Provenance`). Only a person makes something `user_specified`. A rule with a
   `BINDING` provenance may use the `specified` oracle, any other rule only `heuristic`. A rejected rule is never used.
3. **Works without a language model.** The model adds ideas; every feature must be useful with the deterministic part alone.
   Model input is redacted and bounded by an `AgentContract`; results are stored and reused while the content hash or the
   commit is unchanged.
4. **Not tested is never passed.** Say what was not covered and why.
5. **General rules only.** Never read `tests/acceptance/*manifest*`, never open `samples/` to tune a rule, never name a
   sample application, route or text in product code. Precision counts as much as recall: a false alarm is a defect of ours.
6. **Nothing runs on this Mac**: no tests of any size, no servers, browsers, Docker, installs or builds, no vitest and no tsc.
   Only `.venv/bin/ruff check <your files>` and `python3 -m py_compile`. GitHub Actions runs the tests after the lead pushes.
   No commits, no pushes, no agents of your own. If something is refused, do not find another way: report it.

Contracts: `omniqa_contracts/quality.py`, new steps and the `expression` check in `scenario.py`, tables under "quality
intelligence" in `db/models.py`. Change them only when something is wrong, in small exact edits, and report it.

| Owner | Scope |
| --- | --- |
| rules | `modules/business_rules` (new): ingest, contradictions, confirm and reject, API, results per run; `modules/application_model` (new): domain, purpose, facts, annotations; domain packs as data in `application_model/domains/`; `workers/omniqa_worker/repo/rules.py`: limits, enums, transitions, uniqueness, guards and formulas read from code |
| logic | `modules/test_design` (new): scenarios from rules and senior test techniques, risk order, scenario review; worker `logic/` (new): stateful API sequences for `logic.stateful` |
| browser-steps | `workers/omniqa_worker/{browser,api_engine,scenario_runner,http_client}`: `use_session`, `together`, `conditions`, `fault`, `expression`, the new extract sources, personas |
| missions | `modules/missions` (new): objectives, rounds, hypotheses, memory, coverage, stop rules; run kind `mission` in `workflows/`; persona and unusual-path variants of scenarios |
| ux | worker `browser/ux.py` (new) and the `ux` audit check; `modules/ux` (new): heuristics, walkthroughs, consistency between screens; images in `adapters/llm` and `agents/runner.py` |
| quality | `modules/quality` (new): dimensions, index, readiness policy, trends; `defect_intelligence/verify.py` (new) and `classify.py`; reports |
| benchmark | `samples/` new applications with hidden defects, `tests/acceptance`. Must not read or change product code beyond the public API |

Functions between owners (import inside the function that needs them; every one idempotent):

    # business_rules/service.py (rules)
    ingest_source_rules(db, *, project_id, snapshot_id, bundle: AnalysisBundle) -> list[str]   # called by ingest_analysis
    ingest_discovery_rules(db, run_id, bundle: DiscoveryBundle) -> list[str]                    # called by ingest_discovery
    usable(db, project_id, *, feature_ids=None) -> list[BusinessRule]                           # not rejected, not outdated
    record_results(db, run_id) -> None      # from executions whose spec has rule_keys; called before finalize
    # application_model/service.py (rules)
    get(db, project_id) -> ApplicationModel;  refresh(db, run_id) -> None                       # after planning
    risk_patterns(db, project_id) -> list[RiskPattern]                                          # of the recognised domain, else []
    # test_design/service.py (logic)
    design(db, run_id, bundle: DiscoveryBundle, routes: list[SourceRoute]) -> list[ScenarioSpec]   # called by generate_for_run
    plan_stateful(db, run_id) -> str | None;  ingest_stateful(db, run_id, job_id) -> list[str]  # job id; scenario version ids
    review(spec: ScenarioSpec) -> list[str]        # why a scenario proves nothing; empty = good. Also applied to model output
    priority(db, project_id) -> dict[str, float]   # feature id -> risk x uncertainty x impact x novelty / cost, 0..1
    # missions/service.py (missions)
    next_round(db, run_id, round: int) -> list[str]     # scenario version ids; empty = stop, with the reason stored
    finish_round(db, run_id, round: int) -> None        # hypotheses get their outcome, memory is updated
    # ux/service.py (ux)
    review_run(db, run_id) -> list[str]            # finding ids; after the audits were ingested
    # defect_intelligence/verify.py (quality)
    verify(db, finding: Finding) -> None           # fills finding.verification; may lower a classification, never raise it
    # quality/service.py (quality)
    assess(db, run_id) -> QualityAssessment        # called by finalize_run, before the report and the gate

Shared files that several owners touch (`workflows/activities.py`, `workflows/qa_run.py`, `scenarios/service.py`,
`knowledge_graph/service.py`, `test_runs/{router,service}.py`): one line or one small block each, re-read right before the
edit. missions owns the structure of the workflow and adds the calls to `plan_stateful`, `ingest_stateful`, `review_run`,
`record_results`, `refresh` and `assess`; the other owners only write those functions.
