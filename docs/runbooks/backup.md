# Runbook: backup and restore

**Keep the master key somewhere else.** `OMNIQA_MASTER_KEY` is not in a backup. Without it, every stored credential (test
accounts, integrations, webhook secrets, databases, sign-in connections, authenticator apps) is unreadable for good. Store
it, with `OMNIQA_MASTER_KEY_VERSION` and `OMNIQA_MASTER_KEYS_PREVIOUS`, in a password or secret manager that does not
depend on this installation. A backup only holds a fingerprint, so that a restore can say whether the right key is set. An
organization that uses its own KMS key also needs that key.

## Objectives

| | With the nightly backup as delivered | How to do better |
| --- | --- | --- |
| Data that can be lost (RPO) | Up to 24 hours | Run it more often, or add point-in-time recovery of your PostgreSQL provider |
| Time to be back (RTO) | Plan 4 hours: a new database, the restore, a check | Practise it. The time depends on the size, so write down your own |

These are goals to plan with. They have not been measured on real data. A trial restore every quarter gives you real ones.

## What is in it

- PostgreSQL, complete, as one consistent snapshot.
- Every stored object (screenshots, traces, videos, reports, app builds), once per content.
- Not: Redis (holds nothing that matters), Temporal (see below), your `.env` or Kubernetes secrets.

A backup holds customer data. Use an encrypted disk or bucket, limit who can read it, and use another account or provider
than for production. Data that a customer deleted stays in older backups until `prune` removes them, so keep no more than
your privacy policy allows.

## Back up

Compose, for example from the host's cron:

    docker compose --env-file .env -f infrastructure/docker/docker-compose.yml run --rm backup create --target /backups
    docker compose --env-file .env -f infrastructure/docker/docker-compose.yml run --rm backup prune --target /backups --keep 14

`OMNIQA_BACKUP_DIR` in `.env` is the folder on the host, writable for user 10001. Without it the backups are in a Docker
volume on the same disk, which does not survive the loss of the host. `--target s3://bucket/prefix` writes to a bucket.

Kubernetes: add `infrastructure/kubernetes/components/backup` to your overlay, set the bucket in the ConfigMap
`omniqa-backup` and create the secret that the file describes.

The database user must be a superuser, or have `BYPASSRLS` and `pg_read_all_data`. Every command prints JSON lines and ends
with 1 if anything is wrong. Alert when the job fails and when there is no `backup_created` for 26 hours.

## Check

`verify` reads the newest backup completely and compares every checksum. It cannot show that a restore works; the deployment
workflow in CI does that with test data, and a trial restore does it with yours.

## Restore

1. Stop the API, the control worker and all workers.
2. Have an empty database with pgvector available and both roles (`scripts/db_roles.sql`; Compose creates them in a new
   volume). Have an empty object store, or the old one: existing objects are never overwritten.
3. Set the same master key, version and previous keys as at the time of the backup.
4. Run `restore --target ... [--name 20260102T030405Z]`. It refuses a database that is not empty, a wrong key and a damaged
   backup. It writes the objects first and the database in one transaction, then compares row counts and row level security.
5. Start OmniQA. Migrations bring an older backup to the current version.
6. Sign in, open an old screenshot, check one environment, and start a run.

If the master key is lost, `restore --key-lost` goes on. Everyone then has to enter all credentials again and set up
authenticator apps again.

## Temporal

Temporal only holds the progress of running work. PostgreSQL has the runs and the schedules, so a new, empty Temporal is
fine: the control worker creates missing schedules within five minutes, and maintenance continues interrupted runs after ten
minutes. Runs older than two days end as failed.
