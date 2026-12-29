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

| Module | Status | Gap |
| --- | --- | --- |
| 1 Organizations | done | Company sign-in has not been tried with a real identity provider |
| 2 Projects | done | |
| 3 Connections | partial | GitHub, GitLab, Bitbucket and local folders are tested against simulated services only. No Docker environments |
| 4 Repository intelligence | partial | Nine languages. Data flow for Python and JavaScript/TypeScript only. No Rocket, Warp or Poem routes |
| 5 Discovery | done | |
| 6 Knowledge graph | done | |
| 7 Scenarios | done | Database and load tests are set up as checks, not generated as scenarios |
| 8 Exploration | done | |
| 9 Browser engine | partial | No clipboard content checks |
| 10 API engine | partial | GraphQL covers 30 operations and skips required ids and custom scalars |
| 11 Database testing | partial | PostgreSQL, MySQL and SQLite, reading only. Not compared before and after a scenario |
| 12 Visual testing | partial | Pages, components, themes and reduced motion. No vision model |
| 13 Accessibility | partial | axe-core and a keyboard check, which skips WebKit. No screen reader run |
| 14 Security testing | partial | Own rules and known vulnerable packages. No Semgrep or ZAP. Maven, NuGet and `pyproject` pins are not read |
| 15 Performance | partial | Page timing and load tests from one process |
| 16 Desktop | partial | Linux (X11) is tested with a real app in CI. Real input on macOS and Windows is untested. Exploring has only run against a stand-in |
| Desktop app and live view | partial | Installers for Mac and Windows, live view with take-over, proof of site ownership. Not signed, no automatic update, not tried by a person yet (`docs/DESKTOP_APP.md`) |
| Online server | partial | `infrastructure/online.py`. Not tried on a real domain yet |
| 17 Mobile | partial | Android: six system tests pass with a small sample app on an emulator (Android 13) in CI. **iOS has never run, and no real device has been used.** Needs a local agent |
| 18 Test data | done | |
| 19 Investigation | done | Database operations are not inspected |
| 20 Repair | partial | Python, Node, Java, Go, Rust, PHP and C#. The failing scenario is repeated without and with the patch, but not for apps that need a database server |
| 21 Regression | done | |
| 22 CI/CD | partial | Templates for other systems have not been tried live, and the CLI is not published |
| 23 Reports | done | PDFs show `?` for scripts that the font lacks, such as Chinese |
| 24 Notifications | partial | Slack, Teams, email, webhooks, Jira and Linear, none tried live |
| 25 Enterprise | partial | No SAML logout, encrypted assertions or data regions. Customer keys cover stored credentials only, AWS KMS only |
| 14 (PRD section) Billing | partial | Razorpay and Stripe, not tried live. No refunds or tax invoices. Prices and allowances are placeholders |
| 15 (PRD section) Operations | partial | Availability has not been measured. Trace export has not been tried with a real collector |

## Verified in CI

- `Deployment` builds every image, starts the Compose stack, discovers a sample app, stops Redis, checks that the repair
  sandbox isolates, then backs up, deletes all data and restores it.
- `Kubernetes` checks the manifests against the schemas. The cluster test is started by hand and has not run yet.

## Not verified

- No live GitHub App, GitLab, Bitbucket, Jira, Linear, Teams, identity provider, language model, SMTP server, KMS or
  payment provider has been used.
- No independent security review.
- Nothing has run in Kubernetes.

## Needed from the owner

1. GitHub App: id, slug, private key and webhook secret (MVP-03, MVP-19). For sign-in with GitLab or Bitbucket, an
   application there.
2. A server or cloud account, an encrypted place for backups, and a machine of its own for repairs.
3. Real prices and allowances, and a Razorpay or Stripe account.
4. SMTP server. Until then, invitation links go to the person who invites.
5. Optional: a language model key. Without it, hypotheses and written fixes are off; everything else works.

## Next

1. Pass the benchmark gate, then run it every night.
2. First real deployment.
3. Run the mobile worker on an iOS simulator and on a real device.
4. Try each connection with a real account.
5. Independent security review before real customers.
