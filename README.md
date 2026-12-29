# OmniQA

OmniQA explores a web application, works out its features, writes and runs tests, and reports the defects it can
reproduce, with evidence. With source access it also points to the code behind a failure and checks proposed fixes in a
sandbox. It is a multi-tenant service with a dashboard, an API, a CLI and a local agent.

**Status: pre-release.** What works, what is partial and what is missing is listed in
[docs/IMPLEMENTATION_ROADMAP.md](docs/IMPLEMENTATION_ROADMAP.md). Read it before relying on a feature.

## Layout

| Path | Content |
| --- | --- |
| `backend/` | API and control worker: FastAPI, Temporal, PostgreSQL |
| `workers/` | Browser, API, repository, sandbox, desktop and mobile workers |
| `packages/contracts/` | Data contracts shared by the API and the workers |
| `apps/dashboard`, `apps/cli` | React dashboard; `omniqa` command with the local agent |
| `samples/buggyshop` | Sample shop with deliberate defects, used by the benchmark |
| `apps/desktop/` | The app for Mac and Windows, see `docs/DESKTOP_APP.md` |
| `tests/` | Unit, integration, security, desktop and mobile (`system`) and benchmark (`acceptance`) tests |
| `infrastructure/` | Docker Compose, Kubernetes |

## Run it

The full stack needs Docker and several GB of memory.

    cp .env.example .env      # fill in the required values
    docker compose --env-file .env -f infrastructure/docker/docker-compose.yml up --build

The dashboard is then on http://127.0.0.1:5273. Add `--profile sample` to start the sample shop too, and
`--profile repair` to test proposed fixes ([read this first](docs/runbooks/repair-worker.md)).

To put it on the internet with your own domain: [docs/runbooks/online.md](docs/runbooks/online.md).

## Tests

Tests run in GitHub Actions on every push. `Benchmark` is started by hand from the Actions tab: it gives OmniQA the
sample shop without the list of its defects and scores the result. `Deployment` builds the images, starts the Compose stack, uses it,
measures latency and restores a backup; it runs when `infrastructure/` changes.

## Documents

[Product](docs/PRODUCT.md) · [Architecture](docs/architecture/ARCHITECTURE.md) ·
[Module interfaces](docs/architecture/INTERFACES.md) · [Database](docs/DATABASE.md) · [Security](SECURITY.md) ·
[Threat model](docs/security/THREAT_MODEL.md) · Runbooks: [operation](docs/runbooks/execution.md), [backup](docs/runbooks/backup.md),
[repair worker](docs/runbooks/repair-worker.md), [enterprise](docs/runbooks/enterprise.md) ·
[Status and roadmap](docs/IMPLEMENTATION_ROADMAP.md) · [Third-party code](docs/THIRD_PARTY.md)
