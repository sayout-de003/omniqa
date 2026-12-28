"""What the sandbox needs to repeat the failure of a finding: the application's start configuration and the scenario."""

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.enums import ExecutionResultStatus
from omniqa_contracts.protocol import RepairVerifyResult, ReplayTarget, ScenarioResult
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Forbidden, Invalid, NotFound
from ...db import models as m

_MADE_UP = ("test", "dev", "local", "dummy", "example", "sandbox", "fake", "changeme")


# ---------------------------------------------------------------- start configuration
def configuration(db: Session, repository_id: str) -> m.StartConfiguration | None:
    return db.scalar(select(m.StartConfiguration).where(m.StartConfiguration.repository_id == repository_id))


def check_configuration(db: Session, repo: m.Repository, *, commands: list[list[str]], environment: dict[str, str],
                        accounts_environment_id: str | None) -> None:
    from ..test_data import refuse

    for argv in commands:
        for part in argv:
            if found := refuse.problem(part):
                raise Invalid(f"A command holds something that {found}. Nothing secret may go into the sandbox.", code="looks_real")
    for name, value in environment.items():
        if found := refuse.problem(value):
            raise Invalid(f"{name}: this {found}. Nothing secret may go into the sandbox.", code="looks_real")
        if value and refuse.secret_field(name) and not any(w in value.lower() for w in _MADE_UP):
            raise Invalid(f"{name}: use a made-up value here, for example 'sandbox-only'. Never the real one.", code="looks_real")
    if accounts_environment_id:
        env = db.scalar(select(m.Environment).where(m.Environment.id == accounts_environment_id, m.Environment.organization_id == repo.organization_id,
                                                    m.Environment.project_id == repo.project_id))
        if env is None:
            raise NotFound("Environment not found")
        if env.is_production:
            raise Forbidden("Accounts of a production environment are never used in the sandbox", code="production")
        if env.agent_id != repo.agent_id:
            raise Conflict("The environment and the repository must be reached in the same way: both through the same local agent, or both without one")


# ---------------------------------------------------------------- what to repeat
@dataclass
class Replay:
    target: ReplayTarget | None = None
    note: str = ""  # why there is no target
    roles: list[str] = field(default_factory=list)
    environment_id: str | None = None
    failed: dict[str, Any] | None = None  # the check that failed originally


def _origin(url: str) -> tuple[str, str]:
    u = urlsplit(url)
    return u.scheme.lower(), u.netloc.lower()


def relative(value: Any, base_url: str | None) -> Any:
    """Addresses on the tested environment become paths, so that they lead to the application in the sandbox."""
    if isinstance(value, dict):
        return {k: relative(v, base_url) for k, v in value.items()}
    if isinstance(value, list):
        return [relative(v, base_url) for v in value]
    if isinstance(value, str) and base_url and value.lower().startswith(("http://", "https://")):
        try:
            same = _origin(value) == _origin(base_url)
        except ValueError:
            return value
        if same:
            return "/" + value.split("://", 1)[1].partition("/")[2]
    return value


def failed_check(result: dict[str, Any]) -> dict[str, Any] | None:
    a = next((a for a in result.get("assertions") or [] if a.get("passed") is False), None)
    return {"step_index": a.get("step_index"), "kind": (a.get("assertion") or {}).get("kind")} if a else None


def prepare(db: Session, f: m.Finding, repo: m.Repository) -> Replay:
    from ..scenarios.api_auth import api_auth
    from ..scenarios.service import roles_used
    from ..test_data.service import bind

    if not f.scenario_id:
        return Replay(note="The finding does not come from a scenario.")
    config = configuration(db, repo.id)
    if config is None:
        return Replay(note="No start configuration is set for this repository.")
    E = m.ScenarioExecution
    ex = db.scalar(select(E).where(E.scenario_id == f.scenario_id, E.status == ExecutionResultStatus.FAILED).order_by(E.id.desc()).limit(1))
    failed = failed_check(ex.result or {}) if ex else None
    if failed is None:
        return Replay(note="No failed check of the scenario is on record.")
    spec = ScenarioSpec.model_validate(db.get(m.ScenarioVersion, ex.scenario_version_id).spec)
    if spec.adapter not in ("browser", "api"):
        return Replay(note=f"Scenarios for {spec.adapter} cannot be repeated in the sandbox.")
    spec, missing = bind(db, f.project_id, spec)
    if missing:
        return Replay(note=missing)
    roles = [r for r in roles_used(spec) if r != "guest"]
    if roles:
        env = db.get(m.Environment, config.accounts_environment_id) if config.accounts_environment_id else None
        if env is None:
            return Replay(note="The scenario signs in, and the start configuration names no environment whose test accounts can be used.")
        if env.is_production or env.agent_id != repo.agent_id:  # it can have changed since the configuration was saved
            return Replay(note="The test accounts of the chosen environment can no longer be used for this repository.")
        known = set(db.scalars(select(m.TestAccount.role).where(m.TestAccount.environment_id == env.id)))
        if absent := sorted(set(roles) - known):
            return Replay(note=f"The chosen environment has no test account for {', '.join(absent)}.")
    run = db.get(m.TestRun, ex.run_id) if ex.run_id else None
    tested = db.get(m.Environment, run.environment_id) if run and run.environment_id else None
    base = tested.base_url if tested else None
    auth = None
    if run and roles:
        from ...workflows.activities import latest_discovery

        auth = api_auth(latest_discovery(db, run))
        auth = auth and auth.model_copy(update={"token_url": relative(auth.token_url, base)})
    data = spec.model_dump(mode="json")
    spec = ScenarioSpec.model_validate(data | {k: relative(data[k], base) for k in ("steps", "cleanup")})
    target = ReplayTarget(start_command=config.start_command, port=config.port, ready_path=config.ready_path, scenario=spec, api_auth=auth,
                          setup_commands=config.setup_commands, environment=config.environment)
    return Replay(target=target, roles=roles, environment_id=config.accounts_environment_id if roles else None, failed=failed)


# ---------------------------------------------------------------- what it showed
def _same_failure(r: ScenarioResult, failed: dict[str, Any] | None) -> bool:
    checks = [{"step_index": a.step_index, "kind": str(a.assertion.kind)} for a in r.assertions if a.passed is False]
    return failed in checks if failed else bool(checks)


def outcome(r: RepairVerifyResult, failed: dict[str, Any] | None = None) -> tuple[str, str]:
    """(fixed | still_fails | broken | not_shown | not_repeated, a sentence that says so)."""
    before, after = r.replay_before, r.replay
    failing, passing = ExecutionResultStatus.FAILED, ExecutionResultStatus.PASSED
    if before and after and {before.status, after.status} <= {failing, passing}:
        if before.status == passing:
            if after.status == failing:
                return "broken", "The original scenario passes without the patch and fails with it"
            return "not_shown", ("The original failure did not appear in the sandbox: the scenario passes there without the patch too. "
                                 "So this does not show that the patch fixes it")
        if not _same_failure(before, failed):
            return "not_shown", "In the sandbox the scenario fails in another place than originally, so this says nothing about the patch"
        if after.status == passing:
            return "fixed", "The original failure was repeated in the sandbox. It appears without the patch and is gone with it"
        if _same_failure(after, failed):
            return "still_fails", "The original failure was repeated in the sandbox and still appears with the patch"
        return "still_fails", "The original failure is gone with the patch, but the scenario now fails in another place"
    note = r.replay_note.strip() or "The scenario was not run in the sandbox."
    return "not_repeated", f"The original failure was not repeated. {note}".rstrip(".")
