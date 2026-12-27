# Implementation status and roadmap

Status words: **done** = built and covered by an automated test; **partial** = usable, with the gap named; **missing** =
not built; **blocked** = needs something from outside this repository. "Done" does not mean proven in production: nothing
here has served real customers yet.

## Launch criteria (PRD section 18)

| ID | Criterion | Status | Proof or gap |
| --- | --- | --- | --- |
| MVP-01 | Create organization | done | `test_register_then_create_an_organization` |
| MVP-02 | Create project | done | `test_other_tenants_records_answer_404` |
| MVP-03 | Connect GitHub | blocked | Built and tested against a simulated GitHub. Needs a registered GitHub App for a live check |
| MVP-04 | Connect URL | done | `test_environment_check_queues_a_job`, benchmark |
| MVP-05 | Connect localhost | done | `test_local_agent_jobs_go_only_to_that_agent`; the benchmark runs through a local agent |
| MVP-06 | Analyze repository | done | `test_repo_analysis.py`. Route depth differs by language, see module 4 |
| MVP-07 | Discover application | done | `test_exploration` |
| MVP-08 | Build feature graph | done | `test_graph_joins_the_page_to_the_code_and_the_model` |
| MVP-09 | Generate scenarios | done | `test_intelligence_scenarios.py` |
| MVP-10 | Execute tests | done | `test_worker_browser.py` |
| MVP-11 | Capture evidence | done | `test_evidence_upload_download_and_redaction` |
| MVP-12 | Detect failures | done | `test_what_cannot_be_done_is_blocked_never_failed` |
| MVP-13 | Investigate defects | done | `test_failure_becomes_a_confirmed_bug_only_after_it_is_reproduced` |
| MVP-14 | Generate report | done | `test_report_formats_and_gate` |
| MVP-15 | Maintain history | done | `test_regression_comparison_and_fix_verification` |
| MVP-16 | Cancel execution | done | `test_pause_stops_leasing_and_cancel_reaches_the_worker` |
| MVP-17 | Tenant isolation | done | `tests/security` |
| MVP-18 | Usage limits | done | `test_allowance_stops_runs_and_a_spending_cap_extends_it` |
| MVP-19 | CI integration | blocked | Check run and pull request comment are built and tested against a simulated GitHub. Same need as MVP-03 |
| MVP-20 | Failure recovery | done | `test_expired_lease_is_requeued_and_the_old_worker_is_shut_out` |

The benchmark is a separate release gate. Its limits are in `tests/acceptance/gate.yaml`; results are attached to each
`Benchmark` run in GitHub Actions.

## Modules (PRD section 4)

| Module | Status | Missing |
| --- | --- | --- |
| 1 Organizations | partial | Single sign-on |
| 2 Projects | partial | Mobile builds |
| 3 Connections | partial | GitLab, Bitbucket, Docker environments, GraphQL, Android, iOS. Repositories: GitHub or a local folder |
| 4 Repository intelligence | partial | Symbols for Python, JavaScript, TypeScript, Java, Go, Rust, PHP and C#; routes and models only for Python and JavaScript/TypeScript frameworks. No data-flow analysis |
| 5 Discovery | done | |
| 6 Knowledge graph | done | |
| 7 Scenarios | done | Performance load, compatibility and database scenarios are not generated |
| 8 Exploration | partial | Autonomous only: no guided exploration |
| 9 Browser engine | partial | Double-click, right-click, drag and drop, clipboard and download checks. Firefox and WebKit can be selected but are not tested in CI |
| 10 API engine | partial | GraphQL, Schemathesis, imported collections. OpenAPI and observed requests work |
| 11 Database testing | missing | Results are checked through the interface and the API only |
| 12 Visual testing | partial | Page comparison with masks, overflow, clipped content and broken images. No component comparison, no vision model |
| 13 Accessibility | partial | axe-core. No keyboard-only or screen-reader run |
| 14 Security testing | partial | Access between roles, headers, cookies, input probes, secrets in source. No Semgrep, ZAP or vulnerable-dependency scan |
| 15 Performance | partial | Page timing and layout shift only. No load testing |
| 16 Desktop | partial | Linux (X11) is tested with a real app in CI. macOS and Windows drivers compile or load, but real input is untested |
| 17 Mobile | missing | Android and iOS |
| 18 Test data | partial | Encrypted role accounts, unique values and cleanup steps. No datasets, personas, snapshots or resets |
| 19 Investigation | done | Database operations are not inspected |
| 20 Repair | partial | Python and Node projects. The repository's tests run in the sandbox; the original failing scenario is not repeated on the patch. No merge tracking |
| 21 Regression | partial | Schedules, commit and pull request triggers, impact selection, quarantine. Pull requests from forks do not start runs. No maintenance suggestions |
| 22 CI/CD | partial | GitHub directly; any other system through the CLI. No ready-made plugins |
| 23 Reports | partial | HTML, JSON, CSV, JUnit, SARIF for each run, and trends. No PDF, no organization-wide report |
| 24 Notifications | partial | Slack, email, signed webhooks. No Teams, Jira, Linear or weekly summary |
| 25 Enterprise | partial | Custom roles, audit export, retention, own workers through the agent. No SAML, OIDC, SCIM, IP rules, customer keys or regions |
| 14 (PRD section) Billing | partial | Metering, limits, spending cap and invoices. No payment provider and no cost estimate before a run. Allowances and overage prices are placeholders |
| 15 (PRD section) Operations | partial | Leases, retries, dead jobs, one trace id from run to finding. No OpenTelemetry export. The latency and availability targets have not been measured |

## Not verified

- The Compose and Kubernetes files have never been started. Neither deploys the repair sandbox; use
  `omniqa agent --repair` for it.
- No live GitHub App, language model, SMTP server or payment provider has been used.
- No load test and no independent security review.

## Needed from the owner

1. GitHub App: id, slug, private key and webhook secret (MVP-03, MVP-19).
2. Real prices and allowances, and a payment provider.
3. SMTP server. Until then, invitation links go to the person who invites.
4. Optional: a language model key. Without it, hypotheses and written fixes are off; everything else works.

## Next

1. Pass the benchmark gate, then run it every night.
2. First deployment, with backups and measured latency.
3. Repeat the failing scenario against a proposed patch.
4. GitLab, GraphQL and vulnerable-dependency scanning.
5. Load testing with approved targets, then database checks.
6. SSO, then mobile workers.
