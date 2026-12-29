"""Versioned test data, and the values that a scenario gets when it is sent to a worker."""

import json
import re
from typing import Any

from omniqa_contracts.enums import (
    TERMINAL_JOB,
    TERMINAL_RUN,
    Autonomy,
    Operation,
    TestCategory,
)
from omniqa_contracts.protocol import ExecuteScenarioInput
from omniqa_contracts.scenario import (
    Assertion,
    Fill,
    HttpRequest,
    ScenarioSpec,
    Select,
    SetChecked,
    Step,
    Upload,
    http_requests,
)
from sqlalchemy import Text, cast, select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Forbidden, Invalid
from ...core.ids import new_id
from ...db import models as m
from ..environments import ownership
from . import refuse
from .generators import generate
from .schemas import Content

STEPS = ("setup", "teardown")
_PLACEHOLDER = re.compile(r"\{\{\s*data\.([A-Za-z0-9_.-]+)\s*\}\}")
_RESERVED_MAIL = re.compile(r"(?i)@([\w-]+\.)*(example\.(com|org|net)|[\w-]+\.(test|example|invalid)|test|example|invalid|localhost)$")


# ---------------------------------------------------------------- content
def rows(kind: str, name: str, content: Content, seed: int) -> list[dict[str, Any]]:
    """The final values. The same version always gives the same ones."""
    templates = content.rows if kind == "dataset" else [content.fields or {}] * (content.count if kind == "template" else 1)
    if kind in STEPS:
        return []
    return [{f: generate(v.generate, seed=seed, name=name, row=i, field=f) if hasattr(v, "generate") else v for f, v in t.items()}
            for i, t in enumerate(templates)]


def validate(kind: str, name: str, content: Content, seed: int) -> list[dict[str, Any]]:
    filled = {"rows": bool(content.rows), "fields": content.fields is not None, "steps": bool(content.steps)}
    needed = "rows" if kind == "dataset" else "steps" if kind in STEPS else "fields"
    if not filled.pop(needed) or any(filled.values()):
        raise Invalid(f"A {kind} needs {needed} and nothing else")
    if kind in STEPS:
        for i, s in enumerate(content.steps):
            refuse.check(s.model_dump(mode="json"), f"Step {i + 1}")
        return []
    # Only what a person typed can hold a secret by name. A generated password is made up.
    for i, t in enumerate(content.rows or [content.fields or {}]):
        typed = {f: v for f, v in t.items() if not hasattr(v, "generate")}
        options = {f: v.generate.options for f, v in t.items() if hasattr(v, "generate")}
        refuse.check(typed, f"Row {i + 1}")
        refuse.check(options, f"Row {i + 1}")
        if kind == "persona":
            for f, v in typed.items():
                if isinstance(v, str) and re.fullmatch(r"[^@\s]+@[^@\s]+", v) and not _RESERVED_MAIL.search(v):
                    raise Invalid(f"'{f}' could be the address of a real person. Use an address at example.com, or the email generator.",
                                  code="looks_real")
    values = rows(kind, name, content, seed)
    for i, r in enumerate(values):  # a pattern can produce a valid card number too
        for f, v in r.items():
            if found := refuse.problem(v):
                raise Invalid(f"Row {i + 1}.{f}: this {found}.", code="looks_real")
    return values


def current(db: Session, d: m.TestDataset) -> m.TestDatasetVersion:
    return db.scalar(select(m.TestDatasetVersion).where(
        m.TestDatasetVersion.dataset_id == d.id, m.TestDatasetVersion.version == d.current_version))


def save(db: Session, d: m.TestDataset, content: Content, seed: int, author: str) -> m.TestDatasetVersion:
    """Adds the version that `d.current_version` names."""
    validate(d.kind, d.name, content, seed)
    v = m.TestDatasetVersion(organization_id=d.organization_id, dataset_id=d.id, version=d.current_version,
                             content=content.model_dump(mode="json"), seed=seed, author=author)
    db.add(v)
    db.flush()
    return v


def used_by(db: Session, d: m.TestDataset) -> list[tuple[str, str]]:
    """Scenarios whose current steps name it. Steps that were copied into a scenario do not count."""
    S, V = m.Scenario, m.ScenarioVersion
    uses = cast(V.spec, Text).contains(f"data.{d.name}.", autoescape=True)
    if d.kind == "persona":  # also through its role
        role = V.spec["user_role"].astext
        uses |= cast(V.spec, Text).contains("data.persona.") & (role.is_(None) if d.role == "guest" else role == d.role)
    found = db.execute(select(S.id, S.title).join(V, (V.scenario_id == S.id) & (V.version == S.current_version)).where(
        S.project_id == d.project_id, S.state != "archived", uses).order_by(S.title).limit(200))
    return [(i, t) for i, t in found]


# ---------------------------------------------------------------- values for a scenario
def references(spec: ScenarioSpec) -> list[str]:
    text = json.dumps(spec.model_dump(mode="json", exclude={"test_data"}))
    return sorted(set(_PLACEHOLDER.findall(text)))


def bind(db: Session, project_id: str, spec: ScenarioSpec) -> tuple[ScenarioSpec, str | None]:
    """The scenario with exactly the values that it uses, or the reason why one is missing."""
    wanted = references(spec)
    if not wanted:
        return spec, None
    role = spec.user_role or "guest"
    found = {d.name: d for d in db.scalars(select(m.TestDataset).where(
        m.TestDataset.project_id == project_id, m.TestDataset.kind.not_in(STEPS)))}
    persona = sorted((d for d in found.values() if d.kind == "persona" and d.role == role), key=lambda d: d.id)
    values: dict[str, str] = {}
    cache: dict[str, list[dict[str, Any]]] = {}
    for key in wanted:
        name, *rest = key.split(".")
        d = persona[0] if name == "persona" and persona else found.get(name)
        if d is None:
            what = f"No persona exists for the role {role}." if name == "persona" else f"The test data '{name}' does not exist."
            return spec, what
        if d.id not in cache:
            v = current(db, d)
            cache[d.id] = rows(d.kind, d.name, Content.model_validate(v.content), v.seed)
        number = int(rest[0]) if len(rest) == 2 and rest[0].isdigit() else 1 if len(rest) == 1 else 0
        field = rest[-1] if rest else ""
        if not 1 <= number <= len(cache[d.id]) or field not in cache[d.id][number - 1]:
            return spec, f"The test data has no value for {key}."
        value = cache[d.id][number - 1][field]
        values[key] = "" if value is None else str(value).lower() if isinstance(value, bool) else str(value)
    return spec.model_copy(update={"test_data": values}), None


# ---------------------------------------------------------------- reusable steps
def _find(steps: list[Step], block: list[Step]) -> int | None:
    return next((i for i in range(len(steps) - len(block) + 1) if steps[i:i + len(block)] == block), None) if block else None


def _writes(steps: list[Step]) -> bool:
    return any(isinstance(s.do, Fill | Select | SetChecked | Upload) or
               any(r.method not in ("GET", "HEAD", "OPTIONS") for r in http_requests(s.do)) for s in steps)


def with_steps(spec: ScenarioSpec, kind: str, block: list[Step], earlier: list[list[Step]]) -> tuple[ScenarioSpec, bool]:
    """Setup goes before the other steps and teardown to the end of the cleanup. An earlier version of the same steps is replaced."""
    place = "steps" if kind == "setup" else "cleanup"
    steps: list[Step] = list(getattr(spec, place))
    replaced = False
    for old in earlier:
        if (at := _find(steps, old)) is not None:
            steps[at:at + len(old)] = block
            replaced = True
            break
    if not replaced:
        steps = [*block, *steps] if kind == "setup" else [*steps, *block]
    return ScenarioSpec.model_validate(spec.model_dump() | {
        place: [s.model_dump() for s in steps], "mutates_state": spec.mutates_state or _writes(block)}), replaced


def apply_steps(db: Session, scenario: m.Scenario, d: m.TestDataset, author: str) -> bool:
    from ..scenarios.service import add_version
    from ..scenarios.service import current as current_scenario

    if d.kind not in STEPS:
        raise Invalid("Choose test data of the kind setup or teardown")
    if scenario.state == "archived":
        raise Conflict("Restore the scenario before editing it")
    versions = list(db.scalars(select(m.TestDatasetVersion).where(m.TestDatasetVersion.dataset_id == d.id).order_by(m.TestDatasetVersion.version.desc())))
    blocks = [Content.model_validate(v.content).steps for v in versions]
    spec = ScenarioSpec.model_validate(current_scenario(db, scenario).spec)
    new, replaced = with_steps(spec, d.kind, blocks[0], blocks)
    if new == spec:
        raise Conflict("The scenario already has these steps")
    add_version(db, scenario, new, author)
    scenario.state = "draft" if scenario.state == "approved" else scenario.state  # approval was for the earlier steps
    db.flush()
    return replaced


# ---------------------------------------------------------------- reset of an environment
def check_hook(env: m.Environment, url: str) -> str:
    from ..environments.service import check_url, host_of

    if env.is_production:
        raise Forbidden("A production environment cannot be reset", code="production")
    if not env.base_url:
        raise Invalid("This environment has no address")
    if url.startswith("/") and not url.startswith(("//", "/\\")):
        return url
    url = check_url(url, via_agent=bool(env.agent_id))
    if host_of(url) not in env.allowed_hosts:
        raise Invalid("The address must be on one of the environment's allowed hosts")
    return url


def run_hook(db: Session, env: m.Environment, hook: m.ResetHook) -> m.TestJob:
    from ..jobs.service import enqueue

    check_hook(env, hook.url)
    if hook.approved_at is None:
        raise Conflict("A person has to approve this call first", code="not_approved")
    ownership.need(env, "Calls that change data")
    if db.get(m.Project, env.project_id).autonomy == Autonomy.OBSERVE:
        raise Forbidden("The project is in Observe mode, which changes no data", code="observe_only")
    if db.scalar(select(m.TestRun.id).where(m.TestRun.environment_id == env.id, m.TestRun.status.not_in(TERMINAL_RUN)).limit(1)):
        raise Conflict("Wait until the running tests of this environment have ended", code="run_active")
    last = db.get(m.TestJob, hook.last_job_id) if hook.last_job_id else None
    if last and last.status not in TERMINAL_JOB:
        raise Conflict("A reset is already running", code="reset_active")
    call = Step(title="Call the reset endpoint", do=HttpRequest(method=hook.method, url=hook.url, json_body=hook.body, auth_role=hook.auth_role),
                assertions=[Assertion(kind="count_success", number=1, description="The endpoint answers with success")])
    spec = ScenarioSpec(key="environment.reset", title="Reset the environment", category=TestCategory.FUNCTIONAL, adapter="api",
                        user_role=hook.auth_role, mutates_state=True, steps=[call])
    job = enqueue(db, organization_id=env.organization_id, project_id=env.project_id, run_id=None, environment_id=env.id,
                  operation=Operation.API_EXECUTE_SCENARIO, idempotency_key=f"reset:{env.id}:{new_id('n')}",
                  account_roles=[hook.auth_role] if hook.auth_role else [],
                  input=ExecuteScenarioInput(base_url=env.base_url, scenario=spec, scenario_execution_id=""))
    hook.last_job_id = job.id
    db.flush()
    return job


def hook_status(db: Session, hook: m.ResetHook) -> tuple[str | None, str]:
    job = db.get(m.TestJob, hook.last_job_id) if hook.last_job_id else None
    if job is None:
        return None, ""
    if job.status not in TERMINAL_JOB:
        return "running", ""
    result = job.result or {}
    output = result.get("output") or {}
    return output.get("status") or "blocked", str(output.get("summary") or result.get("error") or "")[:500]

