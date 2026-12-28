# Runbook: repair worker

`repair.verify` applies a proposed patch and runs the project's tests before and after it. This is the only place where
customer code is executed. Without a repair worker, proposals stay unverified and everything else works.

## Design

Two containers:

- `repair-worker` fetches the source, applies the patch and drives a Docker client and a browser. It never runs project code.
- `sandbox` is a Docker daemon of its own, rootless: its root is an ordinary user of the host. It listens on a socket file
  that only the repair worker shares. It has no credentials, no Docker socket of the host, and no route to PostgreSQL,
  Redis, Temporal or object storage.

Each job gets new volumes and networks and removes them. Tests run without any network, as an unprivileged user, without
capabilities, on a read-only root. Installing dependencies reaches the package registries through a filtering proxy and
nothing else.

What to know:

- The daemon's container needs relaxed profiles (Compose) or `privileged` (Kubernetes) to create user namespaces. Code that
  breaks out of a test container and then out of rootless Docker is a user without rights on that machine, but shares its
  kernel. So give it **a machine of its own that holds nothing else**, and install kernel updates promptly.
- For a stronger boundary run the pod with Kata Containers, or a daemon with gVisor and `OMNIQA_SANDBOX_RUNTIME=runsc`.
- The nested daemon has no cgroups, so it cannot limit single containers. Its own container carries the memory, CPU and
  process limits, and a worker runs one job at a time. `OMNIQA_SANDBOX_OUTER_LIMITS=1` says that this is so. Without the
  variable a worker refuses a daemon that cannot set limits. Never set it for a daemon that is not limited itself.
- Images stay in the daemon's volume between jobs, also for different customers. They are public base images pinned by
  digest; project code and dependencies are only in volumes that the job removes.

Never mount the host's `/var/run/docker.sock` into any container of OmniQA.

## Compose

    docker compose --env-file .env -f infrastructure/docker/docker-compose.yml --profile repair up -d --build
    docker compose --env-file .env -f infrastructure/docker/docker-compose.yml exec repair-worker python /opt/omniqa/check_sandbox.py

Ubuntu 24.04 and later block user namespaces for programs without a profile. If `sandbox` does not become healthy, set
`kernel.apparmor_restrict_unprivileged_userns=0` in `/etc/sysctl.d/` on this host.

## Kubernetes

Add `infrastructure/kubernetes/components/repair-worker` to your overlay. Label and taint dedicated nodes with
`omniqa.dev/sandbox=true:NoSchedule`, and create the secret `omniqa-worker` (`OMNIQA_WORKER_TOKEN`) also in the namespace
`omniqa-sandbox`. This namespace allows privileged pods, so nobody else should be able to create pods in it.

## Problems

| Message | Meaning |
| --- | --- |
| Docker is not running on this worker | The sandbox container is down. Read its log |
| Docker on this worker cannot limit memory, processes and CPU | See `OMNIQA_SANDBOX_OUTER_LIMITS` above |
| The daemon's disk is full | Remove the volume `sandbox-data` (Compose) or the pod. It only holds images |
