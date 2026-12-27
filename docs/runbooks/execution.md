# Runbook: runs, jobs and workers

## Processes

| Process | Command | Needs |
| --- | --- | --- |
| API | `uvicorn omniqa.core.app:create_app --factory` | PostgreSQL (app and system roles), Redis, object storage |
| Control worker | `python -m omniqa.workflows.worker` | PostgreSQL, Temporal, object storage, outbound HTTPS to GitHub |
| Execution workers | see `workers/` | HTTPS to the API and `OMNIQA_CLOUD_WORKER_KEY`, nothing else |

The control worker creates the Temporal schedule `omniqa-maintenance` (every minute): it starts runs that were created while
Temporal was down, expires jobs that have no run, delivers notifications and deletes evidence past its retention.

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
App has `checks: write` and `pull_requests: write`, and the run has a commit. Pull requests from forks do not start runs.
