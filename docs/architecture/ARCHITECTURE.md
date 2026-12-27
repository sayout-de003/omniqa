# OmniQA architecture

    dashboard / CLI / CI --> API (backend/omniqa, modular monolith) --> PostgreSQL (RLS), Redis, object storage
                                  |  Temporal workflow QARunWorkflow (control worker, DB access)
                                  v
                             test_jobs table  <-- outbound HTTP lease --  workers (workers/), cloud pool or local agent

## Decisions

1. **One job protocol for every worker** (`omniqa_contracts.protocol`). Workers have no database, Temporal or
   organisation credentials. They lease jobs over outbound HTTP and get a token scoped to one job and lease. A
   customer's local agent is the same worker with an organisation-bound token, so no inbound port is needed.
2. **Temporal owns run state.** The workflow creates jobs through activities, then waits for a `job_finished` signal and
   checks for expired leases on a timer. No LLM or agent library holds workflow state.
3. **Tenant isolation twice.** `Ctx.get` and queries filter by organisation; PostgreSQL FORCE RLS backs that up.
   `system_session` bypasses RLS and is only for code that runs before the tenant is known.
4. **The LLM is optional and never decides facts.** Every stage has a deterministic path. LLM output is schema-validated
   and stored as `ai_interpretation`, which can never confirm a defect.
5. **Untrusted input:** page content, repository files, API responses and LLM output are data. Tool permission checks run
   in ordinary code outside the model.
6. **Customer code** is only executed for `repair.verify`, inside a sandbox (Docker: no network, non-root, read-only root,
   dropped capabilities, CPU, memory, process and time limits). Without a sandbox the job fails; it never falls back to
   the host. Repository analysis parses files and never executes them.
7. **SSRF control sits in the worker's network layer:** all browser and HTTP test traffic goes through a filtering proxy
   that checks the host against `NetworkPolicy.allowed_hosts`, resolves DNS once, rejects private, loopback, link-local and
   metadata addresses unless `allow_private`, and connects to the address it checked.

## When a failure becomes a finding

| Evidence | Classification |
| --- | --- |
| `specified` or `universal` assertion failed, and failed again in the reproduce run | confirmed_bug (or the matching specific class) |
| `heuristic` assertion failed and reproduced | potential_bug |
| Failed, then passed on reproduction | flaky_test; the original failure is kept and the run does not count as passed |
| Locator not found, login failed, app unreachable, worker fault | No application finding. Execution is `blocked` |
| AI interpretation only | unverified |

Severity is impact; confidence is strength of evidence. They are set separately.
