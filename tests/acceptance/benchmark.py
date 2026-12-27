"""PRD section 18 benchmark: the real API, control worker and web worker test the sample app, then the result is scored.

    python tests/acceptance/benchmark.py --mode black_box|white_box --out benchmark-results

OmniQA receives the URL and three test accounts, plus the source repository in white_box mode. The manifest is opened
only after the last run has finished, and the connected repository is a copy that holds the sample app alone.

The project is set up through the data model, because connecting an application has its own integration tests. From the
start of the run on, everything goes through the product.

Needs PostgreSQL, Redis and Temporal (see .github/workflows/benchmark.yml). It starts many processes and a browser, so
it refuses to run outside CI unless --allow-local is given.
"""

import argparse
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import psycopg
import yaml

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
APP_PORT, API_PORT = 8600, 8400
APP_URL, API_URL = f"http://127.0.0.1:{APP_PORT}", f"http://127.0.0.1:{API_PORT}"
ROLES = ("staff", "manager", "admin")
TERMINAL = {"completed", "partial", "failed", "cancelled"}
WORKER_OPERATIONS = ["browser.discover", "browser.execute_scenario", "browser.audit", "api.execute_scenario",
                     "repository.analyze", "connection.check"]


class BenchmarkError(Exception):
    """The benchmark could not measure anything. This is different from a poor score."""


# ---------------------------------------------------------------- processes
class Stack:
    def __init__(self, logs: Path):
        self.logs = logs
        self.processes: dict[str, subprocess.Popen] = {}

    def start(self, name: str, argv: list[str], *, env: dict[str, str] | None = None, cwd: Path = ROOT) -> None:
        with (self.logs / f"{name}.log").open("wb") as log:
            self.processes[name] = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, cwd=cwd,
                                                    env=env or dict(os.environ), start_new_session=True)

    def check(self) -> None:
        for name, p in self.processes.items():
            if p.poll() is not None:
                tail = (self.logs / f"{name}.log").read_text(errors="replace")[-3000:]
                raise BenchmarkError(f"{name} exited with code {p.returncode}:\n{tail}")

    def wait_for(self, url: str, seconds: float = 60) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.check()
            try:
                if httpx.get(url, timeout=2).status_code < 500:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        raise BenchmarkError(f"{url} did not answer within {seconds:.0f} seconds")

    def stop(self) -> None:
        running = [p for p in reversed(self.processes.values()) if p.poll() is None]
        for p in running:
            os.killpg(p.pid, signal.SIGTERM)
        for p in running:
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()


@contextmanager
def stack(logs: Path):
    s = Stack(logs)
    try:
        yield s
    finally:
        s.stop()


def prepare_database(work: Path) -> None:
    """A fresh database and fresh keys. Must run before omniqa is imported."""
    admin = os.environ.get("OMNIQA_TEST_ADMIN_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")
    name = f"omniqa_benchmark_{secrets.token_hex(4)}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute((ROOT / "scripts/db_roles.sql").read_text())
        c.execute(f'create database "{name}"')
    creds, host = admin.split("://", 1)[1].rsplit("/", 1)[0].rsplit("@", 1)
    os.environ.update({
        "OMNIQA_ENV": "test",
        "OMNIQA_DATABASE_URL_OWNER": f"postgresql+psycopg://{creds}@{host}/{name}",
        "OMNIQA_DATABASE_URL_APP": f"postgresql+psycopg://omniqa_app:omniqa_app@{host}/{name}",
        "OMNIQA_DATABASE_URL_SYSTEM": f"postgresql+psycopg://omniqa_system:omniqa_system@{host}/{name}",
        "OMNIQA_REDIS_URL": os.environ.get("OMNIQA_REDIS_URL", "redis://127.0.0.1:6379/14"),
        "OMNIQA_STORAGE_PATH": str(work / "objects"),
        "OMNIQA_PUBLIC_URL": API_URL,
        "OMNIQA_TEMPORAL_TASK_QUEUE": f"benchmark-{name}",
        **{f"OMNIQA_{k}": secrets.token_urlsafe(48) for k in ("MASTER_KEY", "TOKEN_SIGNING_KEY", "CLOUD_WORKER_KEY")},
    })
    subprocess.run([sys.executable, "-m", "alembic", "-c", "backend/alembic.ini", "upgrade", "head"], cwd=ROOT, check=True)


def copy_sample_app(work: Path) -> Path:
    """A repository of its own, with a neutral name and history. Nothing in it points at the benchmark."""
    target = work / "stockroom"
    shutil.copytree(ROOT / "samples/buggyshop", target,
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.db"))
    git = ["git", "-c", "user.name=Stockroom", "-c", "user.email=dev@stockroom.test"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "Stockroom 2.4.0"]):
        subprocess.run([*git, *args], cwd=target, check=True)
    return target


# ---------------------------------------------------------------- what a customer would connect
def create_project(source: Path | None) -> dict[str, str]:
    from omniqa.core.crypto import encrypt, new_token
    from omniqa.core.ids import new_id
    from omniqa.core.permissions import DEFAULT_ROLES
    from omniqa.core.tenancy import system_session
    from omniqa.db import models as m

    api_key, api_hash = new_token("oq")
    agent_token, agent_hash = new_token("oqa")
    with system_session() as db:
        org = m.Organization(name="Benchmark", slug=new_id("bench"))
        user = m.User(email="benchmark@example.com", name="Benchmark")
        db.add_all([org, user])
        db.flush()
        owned = {"organization_id": org.id}
        role = m.Role(**owned, key="owner", name="Owner", permissions=sorted(DEFAULT_ROLES["owner"]), built_in=True)
        workspace = m.Workspace(**owned, name="Default")
        agent = m.WorkerAgent(**owned, name="benchmark", token_hash=agent_hash, operations=WORKER_OPERATIONS,
                              local_paths=[str(source)] if source else [])
        db.add_all([role, workspace, agent, m.Subscription(**owned, plan="enterprise")])
        db.flush()
        project = m.Project(**owned, workspace_id=workspace.id, name="Stockroom",
                            budgets={"timeout_seconds": 600, "max_actions": 250, "max_states": 80})
        db.add_all([m.Membership(**owned, user_id=user.id, role_id=role.id), project,
                    m.ApiKey(**owned, name="benchmark", token_hash=api_hash, token_hint=api_key[-4:],
                             scopes=sorted(DEFAULT_ROLES["owner"]), created_by=user.id)])
        db.flush()
        # A disposable copy with seeded data, so every kind of test is allowed.
        env = m.Environment(**owned, project_id=project.id, name="staging", base_url=APP_URL, agent_id=agent.id,
                            allowed_hosts=[f"127.0.0.1:{APP_PORT}"], allow_destructive=True, allow_security_active=True,
                            state="ready")
        db.add(env)
        db.flush()
        for r in ROLES:
            account = m.TestAccount(id=new_id("acct"), **owned, environment_id=env.id, role=r, secret="")
            account.secret = encrypt(org.id, f"account:{account.id}", json.dumps(
                {"username": f"{r}@stockroom.test", "password": f"Stockroom-{r}-1"}))
            db.add(account)
        repository_id = None
        if source:
            repository = m.Repository(**owned, project_id=project.id, provider="local", full_name=str(source),
                                      agent_id=agent.id, state="ready")
            db.add(repository)
            db.flush()
            repository_id = repository.id
        return {"org": org.id, "project": project.id, "environment": env.id, "repository": repository_id,
                "api_key": api_key, "agent_token": agent_token}


def execute_run(s: Stack, ids: dict[str, str], kind: str, minutes: float) -> dict:
    from omniqa.core.tenancy import tenant_session
    from omniqa.modules.test_runs.service import create_run, start_workflow

    with tenant_session(ids["org"]) as db:
        run = create_run(db, organization_id=ids["org"], project_id=ids["project"], environment_id=ids["environment"],
                         repository_id=ids["repository"], kind=kind, trigger="api")
        db.commit()
        run_id = run.id
        start_workflow(run)
    started = time.monotonic()
    last = None
    with httpx.Client(base_url=API_URL, headers={"Authorization": f"Bearer {ids['api_key']}"}, timeout=20) as api:
        while time.monotonic() - started < minutes * 60:
            s.check()
            r = api.get(f"/api/v1/test-runs/{run_id}")
            r.raise_for_status()
            status = r.json()["status"]
            if status != last:
                print(f"[{time.monotonic() - started:6.0f}s] {kind} run {run_id}: {status}", flush=True)
                last = status
            if status in TERMINAL:
                break
            time.sleep(3)
        else:
            api.post(f"/api/v1/test-runs/{run_id}/cancel")
            raise BenchmarkError(f"The {kind} run was still {last} after {minutes:.0f} minutes")
    if last in ("failed", "cancelled"):
        raise BenchmarkError(f"The {kind} run ended as {last}: {r.json().get('status_detail', '')}")
    return {"id": run_id, "status": last, "seconds": round(time.monotonic() - started)}


def reset_sample_app(token: str) -> None:
    httpx.post(f"{APP_URL}/__test__/reset", headers={"X-Test-Token": token}, timeout=20).raise_for_status()


# ---------------------------------------------------------------- measurement
def collect(ids: dict[str, str], first_run: str, repeat_run: str) -> dict:
    from omniqa.core.tenancy import tenant_session
    from omniqa.db import models as m
    from sqlalchemy import func, select

    def statuses(db, run_id: str) -> dict[str, str]:
        return dict(db.execute(select(m.ScenarioExecution.scenario_version_id, m.ScenarioExecution.status).where(
            m.ScenarioExecution.run_id == run_id, m.ScenarioExecution.purpose == "test")).all())

    names = ("id", "title", "classification", "severity", "key", "description", "expected", "actual", "page_url",
             "reproduction", "source_refs", "reproduced_count", "attempted_count")
    with tenant_session(ids["org"]) as db:
        findings = [{n: getattr(f, n) for n in names} for f in db.scalars(select(m.Finding).order_by(m.Finding.id))]
        features = [{"id": f.id, "name": f.name, "key": f.key, "description": f.description, "status": f.status}
                    for f in db.scalars(select(m.Feature).order_by(m.Feature.id))]
        exercised = set(db.scalars(
            select(m.Scenario.feature_id).join(m.ScenarioExecution, m.ScenarioExecution.scenario_id == m.Scenario.id)
            .where(m.ScenarioExecution.run_id == first_run, m.ScenarioExecution.status.in_(("passed", "failed")),
                   m.Scenario.feature_id.is_not(None))))
        usage = dict(db.execute(select(m.UsageEvent.meter, func.sum(m.UsageEvent.quantity)).where(
            m.UsageEvent.run_id == first_run).group_by(m.UsageEvent.meter)).all())
        return {"findings": findings, "features": features, "exercised_feature_ids": sorted(exercised),
                "first": statuses(db, first_run), "repeat": statuses(db, repeat_run), "usage": usage}


def check_public_api(ids: dict[str, str], findings: list[dict]) -> None:
    """The numbers must be the ones a customer sees."""
    seen, cursor = set(), None
    with httpx.Client(base_url=API_URL, headers={"Authorization": f"Bearer {ids['api_key']}"}, timeout=20) as api:
        while True:
            r = api.get(f"/api/v1/projects/{ids['project']}/findings",
                        params={"limit": 100} | ({"cursor": cursor} if cursor else {}))
            r.raise_for_status()
            body = r.json()
            seen |= {x["id"] for x in body["items"]}
            cursor = body.get("next_cursor")
            if not cursor:
                break
    if extra := seen - {f["id"] for f in findings}:
        raise BenchmarkError(f"The API lists findings that the project does not have: {sorted(extra)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=["black_box", "white_box"], required=True)
    parser.add_argument("--out", type=Path, default=ROOT / "benchmark-results")
    parser.add_argument("--minutes", type=float, default=30, help="time limit of one run")
    parser.add_argument("--allow-local", action="store_true")
    args = parser.parse_args()
    if os.environ.get("CI") != "true" and not args.allow_local:
        parser.error("this starts a full stack and a browser. Run it in GitHub Actions, or pass --allow-local.")

    out = (args.out / args.mode).resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="stockroom-") as tmp:
        work = Path(tmp).resolve()
        prepare_database(work)
        app = copy_sample_app(work)
        ids = create_project(app if args.mode == "white_box" else None)
        reset_token = secrets.token_urlsafe(24)
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("OMNIQA_")}
        with stack(out) as s:
            s.start("sample-app", [sys.executable, "-m", "uvicorn", "stockroom.main:app", "--port", str(APP_PORT)], cwd=app,
                    env=inherited | {"STOCKROOM_DB": str(work / "stockroom.db"), "STOCKROOM_TEST_TOKEN": reset_token})
            s.start("api", [sys.executable, "-m", "uvicorn", "omniqa.core.app:create_app", "--factory",
                            "--port", str(API_PORT)])
            s.start("control-worker", [sys.executable, "-m", "omniqa.workflows.worker"])
            # The worker gets its own token and nothing else: no database, storage or signing key.
            s.start("web-worker", [sys.executable, "-m", "omniqa_worker"], env=inherited | {
                "OMNIQA_WORKER_API_URL": API_URL, "OMNIQA_WORKER_TOKEN": ids["agent_token"],
                "OMNIQA_WORKER_NAME": "benchmark", "OMNIQA_WORKER_OPERATIONS": json.dumps(WORKER_OPERATIONS),
                "OMNIQA_WORKER_LOCAL_PATHS": json.dumps([str(app)] if args.mode == "white_box" else []),
                "OMNIQA_WORKER_CHROMIUM_SANDBOX": os.environ.get("OMNIQA_WORKER_CHROMIUM_SANDBOX", "true")})
            s.wait_for(f"{APP_URL}/login")
            s.wait_for(f"{API_URL}/readyz")

            first = execute_run(s, ids, "full", args.minutes)
            reset_sample_app(reset_token)
            repeat = execute_run(s, ids, "regression", args.minutes)
            data = collect(ids, first["id"], repeat["id"])
            check_public_api(ids, data["findings"])

    from scoring import Claim, check_gate, score, to_markdown

    manifest = yaml.safe_load((HERE / "buggyshop_manifest.yaml").read_text())
    gate = yaml.safe_load((HERE / "gate.yaml").read_text())[args.mode]
    result = score(manifest, app_root=ROOT / "samples/buggyshop", claims=[Claim(**f) for f in data["findings"]],
                   features=data["features"], exercised_feature_ids=set(data["exercised_feature_ids"]),
                   first=data["first"], repeat=data["repeat"], usage=data["usage"] | {"run_seconds": first["seconds"]})
    failures = check_gate(result, gate)
    (out / "raw.json").write_text(json.dumps(data, indent=2, default=str))
    (out / "result.json").write_text(json.dumps(
        {"mode": args.mode, "runs": [first, repeat], "gate_failures": failures, **result}, indent=2, default=str))
    report = to_markdown(args.mode, result, failures)
    (out / "result.md").write_text(report)
    print(report)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkError as e:
        print(f"::error::Benchmark could not finish: {e}", file=sys.stderr)
        sys.exit(2)
