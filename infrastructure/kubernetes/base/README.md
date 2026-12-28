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

## Components

Add them to your overlay under `components:`.

| Folder | Content | Read first |
| --- | --- | --- |
| `../components/backup` | Nightly backup of PostgreSQL and objects to a bucket | `docs/runbooks/backup.md` |
| `../components/repair-worker` | Tests proposed fixes. Runs customer code, so it needs nodes of its own | `docs/runbooks/repair-worker.md` |

    apiVersion: kustomize.config.k8s.io/v1beta1
    kind: Kustomization
    resources: [../base]
    components: [../components/backup, ../components/repair-worker]

## Monitoring

`kubectl label namespace <yours> omniqa/monitoring=true` lets that namespace read port 9464 of the API and the control worker,
and lets OmniQA send traces to port 4318 there. Set `OMNIQA_OTLP_ENDPOINT` in `omniqa-config` and
`OMNIQA_WORKER_OTLP_ENDPOINT` on the workers. The metrics are explained in `docs/runbooks/execution.md`.

## Scaling

- API: one replica more for each 50% of steady CPU use. Two are the minimum for updates without a gap.
- `web-worker` runs one job per pod. The autoscaler in `workers.yaml` uses CPU, which reacts late. With
  [KEDA](https://keda.sh) and Prometheus, replace it by the age of the queue:

      apiVersion: keda.sh/v1alpha1
      kind: ScaledObject
      metadata: {name: web-worker, namespace: omniqa-workers}
      spec:
        scaleTargetRef: {name: web-worker}
        minReplicaCount: 2
        maxReplicaCount: 20
        cooldownPeriod: 600
        triggers:
          - type: prometheus
            metadata:
              serverAddress: http://prometheus.monitoring:9090
              query: sum(max by (operation) (omniqa_jobs_waiting{pool="cloud",operation!="repair.verify"}))
              threshold: "2"

  `max` because every control worker reports the same queue. Alert on `omniqa_job_queue_age_seconds`, which shows when the
  maximum is not enough.
- `repair-worker`: scale by hand. Each replica needs 5 CPUs and 9 GB on a dedicated node.

CI validates these files against the schemas. The workflow `Kubernetes`, started by hand, also runs them in a kind cluster.
