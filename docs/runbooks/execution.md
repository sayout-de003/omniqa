# Runbook: runs, jobs and workers

## Processes

| Process | Command | Needs |
| --- | --- | --- |
| API | `uvicorn omniqa.core.app:create_app --factory` | PostgreSQL (app and system roles), Redis, object storage |
| Control worker | `python -m omniqa.workflows.worker` | PostgreSQL, Temporal, object storage, outbound HTTPS to GitHub |
| Execution workers | see `workers/` | HTTPS to the API and `OMNIQA_CLOUD_WORKER_KEY`, nothing else |

The control worker creates the Temporal schedule `omniqa-maintenance` (every minute): it starts runs that were created while
Temporal was down, continues runs whose workflow was lost, expires jobs that have no run, delivers notifications and deletes evidence past its retention.

## A run stays `queued`

1. `needs_approval: true` in `GET /api/v1/test-runs/{id}`: someone with `runs:approve_sensitive` has to approve it.
2. Otherwise Temporal or the control worker is down. Look for `run_start_deferred` in the API log. Once both are back,
   maintenance starts the run within a minute. Nothing has to be repaired by hand.

## A run stays in one phase

Look at its open jobs: `select id, operation, status, attempt, worker_name, lease_expires_at from test_jobs where run_id = '...'`.

- `queued`, no attempt: no worker accepts this operation, or the environment uses a local agent that is offline
  (`worker_agents.last_seen_at`). After 30 minutes the job fails and the run ends as `partial` or `failed`.
- `leased`: the worker is busy. A silent worker loses its lease after 45 seconds. The job is retried up to 3 times with
  backoff and is then `dead`. Its scenarios are `blocked`, which is never a pass and never a defect.
- Run paused: nothing is leased. After 24 hours the run is cancelled.

## Stop everything

- One run: `POST /api/v1/test-runs/{id}/cancel`. Queued jobs never start; leased ones stop at the next heartbeat (5 s).
  This works without Temporal.
- All cloud workers: rotate `OMNIQA_CLOUD_WORKER_KEY` and restart the API. No new job can be leased.
- All running jobs too: rotate `OMNIQA_TOKEN_SIGNING_KEY`. Every execution token becomes invalid at once.

## `evidence_integrity_failure` in the log

A stored file no longer matches its SHA-256. Treat it as tampering or storage corruption: keep the object, check the bucket's
access log, and restore the object from a backup. Do not change `evidence_assets.sha256`.

## GitHub results are missing

`announce_run` retries for a few minutes and never changes the run's result. Check that the integration is `connected`, the
App has `checks: write` and `pull_requests: write`, and the run has a commit. For deployments it also needs `deployments: read`
and the event `deployment_status`.

## A push, merge request or deployment starts no run

- GitLab and Bitbucket: `GET /api/v1/repositories/{id}/webhook` says whether the webhook is installed and when it was last
  called. `POST` to the same address installs it again. GitLab switches a webhook off after repeated failures.
- `webhook_without_environment` in the log: no ready environment fits. A deployment needs one with the same name or host.
- `webhook_run_refused`: a limit of the plan or budget.
- Pull requests from forks wait for an approval (`needs_approval`). Without one they never start.

## A finding and its issue differ

The sweep runs every minute. `GET /api/v1/findings/{id}/issues` shows `last_error`. After 8 failed attempts it stops;
`POST /api/v1/issues/{id}/sync` tries again.

## Dead jobs

A job is `dead` after its last attempt: the worker went silent or failed each time. It never runs again by itself, and the
run goes on without it. `omniqa_jobs_finished_total{status="dead"}` counts them.

1. `select id, operation, attempt, worker_name, result->>'error', finished_at from test_jobs where status = 'dead' order by
   finished_at desc limit 20`.
2. Many of one operation: look at the workers of that pool. Memory limits (`OOMKilled`) are the usual cause.
3. One application only: its pages may crash the browser. The run's timeline shows where.
4. After the cause is fixed, start a new run. Do not change the row.

## Outages

| Down | What happens | Afterwards |
| --- | --- | --- |
| Redis | Live pages update every few seconds instead of at once. Rate limits do not count; the account lockout does. A request waits at most a few seconds, then attempts pause for 10 s | Nothing to do |
| Temporal | New runs stay `queued`; running jobs finish and their results are stored | Maintenance starts and continues runs. If Temporal lost its data, schedules are back within 5 minutes and interrupted runs continue after 10 |
| Control worker | As with Temporal, and nothing is delivered or cleaned up | Nothing to do |
| API or PostgreSQL | Workers retry for about a minute, then give up the job; its lease expires and it is tried again | Nothing to do |
| Object storage | Uploads and reports fail; jobs are tried again | Look for `partial` runs of that time |

## Stopping and updating

Every process ends by itself after `SIGTERM`. A worker takes no new job and has 60 s to finish the current one, then it
gives the job back. Leave it more time than that: 120 s in our files. The API waits 20 s for open requests, the control worker 30 s
for activities. A killed process loses nothing for good, but its jobs wait for the lease to expire.

## Metrics

`OMNIQA_METRICS_BIND=0.0.0.0:9464` turns on a Prometheus endpoint in the API and the control worker. It has no sign-in, so
never publish the port. In Kubernetes only namespaces with the label `omniqa/monitoring=true` reach it.

| Metric | Use |
| --- | --- |
| `omniqa_http_seconds` | Requests by route, method and status. Goal: 95% of reads under 300 ms |
| `omniqa_job_dispatch_seconds` | From ready to leased. Goal: 95% under 5 s |
| `omniqa_job_queue_age_seconds`, `omniqa_jobs_waiting`, `omniqa_jobs_leased` | Queue now, from the control worker. `pool="agent"` waits for a customer's own agent |
| `omniqa_job_lease_expired_total` | Workers that went silent |
| `omniqa_jobs_finished_total`, `omniqa_runs_finished_total` | Results. `dead` and `failed` deserve a look |

Alerts to start with: queue age of the pool `cloud` above 120 s for 5 minutes; any `dead` job in 15 minutes; more than 1% of requests
with status 5xx; the endpoint of the control worker gone for 5 minutes.

## Traces

`OMNIQA_OTLP_ENDPOINT` (API and control worker) and `OMNIQA_WORKER_OTLP_ENDPOINT` (workers) send OpenTelemetry traces to a
collector over HTTP, for example `http://collector:4318`. A run is one trace from the start through workflow, activities, jobs and
the requests of the worker. Its OpenTelemetry id is the first 32 hex digits of `sha256("omniqa/trace/" + trace_id)`:

    printf 'omniqa/trace/%s' tr_... | shasum -a 256 | cut -c1-32

Spans hold ids, route templates, host names, methods and status codes. They never hold paths of tested pages, queries, bodies, messages
or names. Host names of customers' applications are in them, so treat the collector as internal.

See also [backup and restore](backup.md) and [the repair worker](repair-worker.md).
