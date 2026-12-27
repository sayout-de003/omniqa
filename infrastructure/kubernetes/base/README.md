# Kubernetes base

Bring your own PostgreSQL 16 with pgvector, Redis, Temporal, S3-compatible bucket, ingress controller with TLS, and a CNI
that enforces NetworkPolicy. Then:

1. Create the database roles with `scripts/db_roles.sql` and set real passwords.
2. Create three secrets (use a secret manager, not files in git):
   - `omniqa-migrate` in `omniqa`: `OMNIQA_DATABASE_URL_OWNER`
   - `omniqa-control` in `omniqa`: `OMNIQA_DATABASE_URL_APP`, `OMNIQA_DATABASE_URL_SYSTEM`, `OMNIQA_REDIS_URL`,
     `OMNIQA_MASTER_KEY`, `OMNIQA_TOKEN_SIGNING_KEY`, `OMNIQA_CLOUD_WORKER_KEY` and any optional ones from `.env.example`
   - `omniqa-worker` in `omniqa-workers`: `OMNIQA_WORKER_TOKEN` (the value of `OMNIQA_CLOUD_WORKER_KEY`)
3. In an overlay, set the addresses in `omniqa-config`, the image digests and an Ingress to the `dashboard` service.
   Local agents also need `/internal/v1` routed to the `api` service; the dashboard does not proxy it.
4. `kubectl apply -k <overlay>`

`repair.verify` runs customer code and is not deployed here. Run that worker on dedicated virtual machines that hold
nothing else, never with a Docker socket mounted into this cluster.
