"""PRD section 18 benchmark: the real API, control worker and web worker test one application, then the result is scored.

    python tests/acceptance/benchmark.py --application NAME --mode black_box|white_box|twin --out benchmark-results

OmniQA receives the URL and the test accounts, plus the source repository in white_box and twin mode. The manifest is
opened only after the last run has finished, and the connected repository is a copy that holds the application alone.
Twin mode runs the corrected variant once: whatever is claimed there is a false alarm. See docs/architecture/BENCHMARK.md.

The project is set up through the data model, because connecting an application has its own integration tests. From the
start of the run on, everything goes through the product.

With --brain claude, Claude Code works on the project after the first run, see brain.py. The result then also compares OmniQA alone,
with Claude, and after the checker.

Needs PostgreSQL, Redis and Temporal (see .github/workflows/benchmark.yml). It starts many processes and a browser, so
it refuses to run outside CI unless --allow-local is given.
"""

import argparse
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import brain
import httpx
import psycopg
import scoring
import yaml
from applications import APPLICATIONS, HERE, ROOT, Application, commit, prepare

APP_PORT, API_PORT = 8600, 8400
APP_URL, API_URL = f"http://127.0.0.1:{APP_PORT}", f"http://127.0.0.1:{API_PORT}"
TERMINAL = {"completed", "partial", "failed", "cancelled"}
WORKER_OPERATIONS = ["browser.discover", "browser.execute_scenario", "browser.audit", "api.execute_scenario",
                     "repository.analyze", "connection.check", "logic.stateful"]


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


# ---------------------------------------------------------------- what a customer would connect
def create_project(app: Application, source: Path | None) -> dict[str, str]:
    from omniqa.core.crypto import encrypt, new_token
    from omniqa.core.ids import new_id
    from omniqa.core.permissions import DEFAULT_ROLES
    from omniqa.core.tenancy import system_session
    from omniqa.db import models as m

    api_key, api_hash = new_token("oq")
    agent_token, agent_hash = new_token("oqa")
    brain_key, brain_hash = new_token("oq")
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
        project = m.Project(**owned, workspace_id=workspace.id, name=app.title,
                            budgets={"timeout_seconds": 600, "max_actions": 250, "max_states": 80})
        db.add_all([m.Membership(**owned, user_id=user.id, role_id=role.id), project,
                    m.ApiKey(**owned, name="benchmark", token_hash=api_hash, token_hint=api_key[-4:],
                             scopes=sorted(DEFAULT_ROLES["owner"]), created_by=user.id),
                    m.ApiKey(**owned, name="Claude", token_hash=brain_hash, token_hint=brain_key[-4:], scopes=brain.MAY, created_by=user.id)])
        db.flush()
        # A disposable copy with seeded data, so every kind of test is allowed.
        env = m.Environment(**owned, project_id=project.id, name="staging", base_url=APP_URL, agent_id=agent.id,
                            allowed_hosts=[f"127.0.0.1:{APP_PORT}"], allow_destructive=True, allow_security_active=True,
                            state="ready")
        db.add(env)
        db.flush()
        for r, (username, password) in app.accounts.items():
            account = m.TestAccount(id=new_id("acct"), **owned, environment_id=env.id, role=r, secret="")
            account.secret = encrypt(org.id, f"account:{account.id}", json.dumps(
                {"username": username, "password": password}))
            db.add(account)
        repository_id = None
        if source:
            repository = m.Repository(**owned, project_id=project.id, provider="local", full_name=str(source),
                                      agent_id=agent.id, state="ready")
            db.add(repository)
            db.flush()
            repository_id = repository.id
        return {"org": org.id, "project": project.id, "environment": env.id, "repository": repository_id,
                "api_key": api_key, "agent_token": agent_token, "brain_key": brain_key}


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
def collect_coverage(ids: dict[str, str], run_id: str) -> dict:
    """Read right after the first run, because a later run replaces the last result of a rule."""
    from omniqa.core.tenancy import tenant_session
    from omniqa.db import models as m
    from sqlalchemy import select

    with tenant_session(ids["org"]) as db:
        rules = [{"key": r.key, "statement": r.statement, "definition": r.definition, "provenance": r.provenance,
                  "last_result": r.last_result if r.last_checked_run_id == run_id else "not_tested"}
                 for r in db.scalars(select(m.BusinessRule).where(m.BusinessRule.status != "rejected").order_by(m.BusinessRule.id))]
        results = db.scalars(select(m.ScenarioExecution.result).where(
            m.ScenarioExecution.run_id == run_id, m.ScenarioExecution.status.in_(("passed", "failed")))).all()
        stateful = db.scalars(select(m.TestJob.result).where(
            m.TestJob.run_id == run_id, m.TestJob.operation == "logic.stateful")).all()
        blocked = [f"{key}: {(result or {}).get('summary', '')}"[:400] for key, result in db.execute(
            select(m.Scenario.key, m.ScenarioExecution.result).join(m.Scenario, m.Scenario.id == m.ScenarioExecution.scenario_id).where(
                m.ScenarioExecution.run_id == run_id, m.ScenarioExecution.status == "blocked").order_by(m.Scenario.key))]
    return {"rules": rules, "blocked": blocked, "executions": [scoring.execution_lines(x) for x in results],
            "transitions_seen": [t for x in stateful for t in ((x or {}).get("output") or {}).get("transitions_seen", [])]}


def collect(ids: dict[str, str], first_run: str, repeat_run: str | None) -> dict:
    from omniqa.core.tenancy import tenant_session
    from omniqa.db import models as m
    from sqlalchemy import func, select

    def statuses(db, run_id: str) -> dict[str, str]:
        return dict(db.execute(select(m.ScenarioExecution.scenario_version_id, m.ScenarioExecution.status).where(
            m.ScenarioExecution.run_id == run_id, m.ScenarioExecution.purpose == "test")).all())

    names = ("id", "title", "classification", "severity", "key", "description", "expected", "actual", "page_url",
             "reproduction", "source_refs", "reproduced_count", "attempted_count", "dimension", "verification")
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
                "first": statuses(db, first_run), "repeat": statuses(db, repeat_run) if repeat_run else {}, "usage": usage}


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
    parser.add_argument("--application", choices=sorted(APPLICATIONS), default="buggyshop")
    parser.add_argument("--mode", choices=scoring.MODES, required=True)
    parser.add_argument("--out", type=Path, default=ROOT / "benchmark-results")
    parser.add_argument("--minutes", type=float, default=30, help="time limit of one run")
    parser.add_argument("--brain", choices=["none", "claude"], default="none")
    parser.add_argument("--model", default="", help="model of Claude Code, its own default when empty")
    parser.add_argument("--budget", type=float, default=5, help="most US dollars that Claude may use")
    parser.add_argument("--brain-minutes", type=float, default=60, help="time limit of Claude")
    parser.add_argument("--allow-local", action="store_true")
    args = parser.parse_args()
    if os.environ.get("CI") != "true" and not args.allow_local:
        parser.error("this starts a full stack and a browser. Run it in GitHub Actions, or pass --allow-local.")
    # Only Claude gets this key, not the application or the services.
    anthropic_key = os.environ.pop("ANTHROPIC_API_KEY", "")
    if args.brain == "claude" and not anthropic_key:
        parser.error("--brain claude needs ANTHROPIC_API_KEY")
    app, twin, with_source = APPLICATIONS[args.application], args.mode == "twin", args.mode != "black_box"
    if twin and "twin" not in app.variants:
        parser.error(f"{app.key} has no corrected twin")

    out = (args.out / f"{app.key}-{args.mode}").resolve()
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f"{app.package}-") as tmp:
        work = Path(tmp).resolve()
        prepare_database(work)
        copy = prepare(app, work / app.package, "twin" if twin else "exam")
        commit(app, copy)
        ids = create_project(app, copy if with_source else None)
        reset_token = secrets.token_urlsafe(24)
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("OMNIQA_")}
        with stack(out) as s:
            s.start("sample-app", app.command(APP_PORT), cwd=copy,
                    env=inherited | app.environment(work / f"{app.package}.db", reset_token))
            s.start("api", [sys.executable, "-m", "uvicorn", "omniqa.core.app:create_app", "--factory",
                            "--port", str(API_PORT)])
            s.start("control-worker", [sys.executable, "-m", "omniqa.workflows.worker"])
            # The worker gets its own token and nothing else: no database, storage or signing key.
            s.start("web-worker", [sys.executable, "-m", "omniqa_worker"], env=inherited | {
                "OMNIQA_WORKER_API_URL": API_URL, "OMNIQA_WORKER_TOKEN": ids["agent_token"],
                "OMNIQA_WORKER_NAME": "benchmark", "OMNIQA_WORKER_OPERATIONS": json.dumps(WORKER_OPERATIONS),
                "OMNIQA_WORKER_LOCAL_PATHS": json.dumps([str(copy)] if with_source else []),
                "OMNIQA_WORKER_CHROMIUM_SANDBOX": os.environ.get("OMNIQA_WORKER_CHROMIUM_SANDBOX", "true")})
            s.wait_for(f"{APP_URL}/login")
            s.wait_for(f"{API_URL}/readyz")

            runs = [execute_run(s, ids, "full", args.minutes)]
            coverage = collect_coverage(ids, runs[0]["id"])
            thinking: dict | None = None
            if args.brain == "claude":
                alone = collect(ids, runs[0]["id"], None)["findings"]
                reset_sample_app(reset_token)
                empty = work / "empty"
                empty.mkdir()
                private = work / "private"
                private.mkdir(mode=0o700)
                thinking = brain.work(ids, api_url=API_URL, key=ids["brain_key"], anthropic_key=anthropic_key, folder=copy if with_source else empty,
                                      private=private, source=with_source, model=args.model, budget=args.budget, minutes=args.brain_minutes,
                                      log=out / "claude.log")
                s.check()
                if thinking["failed"]:
                    raise BenchmarkError(f"Claude could not work: {thinking['report'][:500]}")
                together = collect(ids, runs[0]["id"], None)["findings"]
                thinking["findings"] = {"OmniQA alone": alone, "With Claude": together, "After the checker": brain.kept(together)}
            if not twin:
                reset_sample_app(reset_token)
                runs.append(execute_run(s, ids, "regression", args.minutes))
            data = collect(ids, runs[0]["id"], None if twin else runs[1]["id"]) | {"coverage": coverage}
            check_public_api(ids, data["findings"])

    (out / "raw.json").write_text(json.dumps(data | {"brain": thinking}, indent=2, default=str))
    manifest = yaml.safe_load(app.manifest.read_text())
    gates = yaml.safe_load((HERE / ("gate.yaml" if app.key == "buggyshop" else "gate_applications.yaml")).read_text())

    def claims_of(findings: list[dict]) -> list[scoring.Claim]:
        return [scoring.Claim(**{k: v for k, v in f.items() if k != "verification"}) for f in findings]

    claims = claims_of(data["findings"])
    usage = {k: float(v) for k, v in data["usage"].items()} | {"run_seconds": runs[0]["seconds"]}
    if twin:
        result = scoring.score_twin(manifest, claims, usage)
    else:
        result = scoring.score(manifest, app_root=app.source, claims=claims, features=data["features"],
                               exercised_feature_ids=set(data["exercised_feature_ids"]), first=data["first"],
                               repeat=data["repeat"], usage=usage)
        if "rules" in manifest:
            result["coverage"] = scoring.score_coverage(manifest, **coverage, detected=set(result["defects"]["matches"]))
    if thinking:
        result["brain"] = {**{k: thinking[k] for k in ("stopped", "cost_usd")}, "model": args.model or "default",
                           "stages": {name: scoring.stage(manifest, claims_of(found)) for name, found in thinking["findings"].items()}}
    failures = scoring.check_gate(result, gates[args.mode])
    (out / "result.json").write_text(json.dumps(
        {"application": app.key, "mode": args.mode, "runs": runs, "gate_failures": failures, **result}, indent=2, default=str))
    report = (scoring.twin_to_markdown(app.key, result, failures) if twin
              else scoring.to_markdown(args.mode if app.key == "buggyshop" else f"{app.key}, {args.mode}", result, failures))
    if thinking:
        report += scoring.stages_to_markdown(result["brain"]["stages"], twin) + f"\nClaude used about ${thinking['cost_usd'] or 0:.2f}" + (
            " and was stopped at the time limit.\n" if thinking["stopped"] else ".\n")
        (out / "claude.md").write_text(thinking["report"])
    (out / "result.md").write_text(report)
    print(report)
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BenchmarkError as e:
        print(f"::error::Benchmark could not finish: {e}", file=sys.stderr)
        sys.exit(2)
