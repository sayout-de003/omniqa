"""Builds of mobile apps, and what an Android or iOS environment tests with them."""

from dataclasses import dataclass

from omniqa_contracts.builds import BadBuild, read_build
from omniqa_contracts.enums import EvidenceType, Operation
from omniqa_contracts.scenario import LaunchApp, ScenarioSpec
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import Conflict, Invalid
from ...core.storage import get_storage
from ...db.models import (
    Application,
    Environment,
    EvidenceAsset,
    MobileBuild,
    MobileSettings,
    TestRun,
    WorkerAgent,
)
from ..evidence import service as evidence

PLATFORMS = {"android": "Android", "ios": "iOS"}
MIME = {"android": "application/vnd.android.package-archive", "ios": "application/zip"}


@dataclass(frozen=True)
class MobileTarget:
    platform: str
    app_id: str
    build_id: str | None = None  # None = on the device already
    evidence_id: str | None = None
    version: str = ""
    device: str | None = None


# ---------------------------------------------------------------- builds
def add_build(db: Session, app: Application, *, data: bytes, file_name: str, uploaded_by: str) -> tuple[MobileBuild, bool]:
    """Returns the build and whether it is new. The same file is stored once per application."""
    if app.kind not in PLATFORMS:
        raise Invalid("Choose an application of the kind Android or iOS.")
    if len(data) > evidence.MAX_BYTES:
        raise evidence.TooLarge("A build can be at most 200 MB.")
    try:
        info = read_build(data)
    except BadBuild as e:
        raise Invalid(str(e), code="bad_build") from None
    if info.platform != app.kind:
        raise Invalid(f"This is a build for {PLATFORMS[info.platform]}, but the application is for {PLATFORMS[app.kind]}.")
    asset = evidence.store(
        db, project_id=app.project_id, run_id=None, type=EvidenceType.APP_BUILD, data=data, mime_type=MIME[info.platform],
        label=f"{info.app_id} {info.version_name}".strip(), extra={"app_id": info.app_id, "version": info.version_name},
        application_version=info.version_name[:120] or None)
    old = db.scalar(select(MobileBuild).where(MobileBuild.application_id == app.id, MobileBuild.sha256 == asset.sha256))
    if old:
        _erase(db, asset)
        return old, False
    row = MobileBuild(
        organization_id=app.organization_id, project_id=app.project_id, application_id=app.id, evidence_id=asset.id,
        platform=info.platform, app_id=info.app_id, version_name=info.version_name, version_code=info.version_code,
        min_os=info.min_os, permissions=info.permissions, file_name=file_name.replace("\0", "")[:200], size=asset.size,
        sha256=asset.sha256, uploaded_by=uploaded_by)
    db.add(row)
    db.flush()
    from ..usage.service import record_usage

    record_usage(db, organization_id=app.organization_id, project_id=app.project_id, run_id=None, meter="evidence_bytes",
                 quantity=asset.size, idempotency_key=f"evidence:{asset.id}")
    return row, True


def _erase(db: Session, asset: EvidenceAsset) -> None:
    get_storage().delete(asset.storage_key)
    db.delete(asset)
    db.flush()


def delete_build(db: Session, row: MobileBuild) -> None:
    if db.scalar(select(MobileSettings.id).where(MobileSettings.build_id == row.id).limit(1)):
        raise Conflict("An environment is set to test this build. Choose another build there first.")
    asset = db.get(EvidenceAsset, row.evidence_id)
    db.delete(row)
    db.flush()
    if asset:
        _erase(db, asset)


# ---------------------------------------------------------------- environments
def platform_of(db: Session, env: Environment) -> str | None:
    """android, ios, or None for every other environment. The environment's application decides."""
    kind = db.scalar(select(Application.kind).where(Application.id == env.application_id)) if env.application_id else None
    return kind if kind in PLATFORMS else None


def settings_of(db: Session, env: Environment) -> MobileSettings | None:
    return db.scalar(select(MobileSettings).where(MobileSettings.environment_id == env.id))


def put_settings(db: Session, env: Environment, *, build: MobileBuild | None, installed_app_id: str | None,
                 device: str | None) -> MobileSettings:
    platform = platform_of(db, env)
    if platform is None:
        raise Invalid("This is not an Android or iOS environment. Choose a mobile application for it first.")
    if build and installed_app_id:
        raise Invalid("Choose a build, or an app that is on the device already, but not both.")
    if build and build.application_id != env.application_id:
        raise Invalid("This build belongs to another application.")
    app_id = build.app_id if build else installed_app_id
    if app_id and app_id not in env.allowed_apps:
        raise Invalid(f"Add {app_id} to the environment's allowed apps first.", code="app_not_allowed")
    row = settings_of(db, env)
    if row is None:
        row = MobileSettings(organization_id=env.organization_id, environment_id=env.id)
        db.add(row)
    row.build_id, row.installed_app_id, row.device = build.id if build else None, installed_app_id, device
    db.flush()
    return row


def target_of(db: Session, env: Environment, *, build_id: str | None = None) -> MobileTarget:
    """What to install and test. Raises Conflict with a reason that a person can act on. `build_id` overrides the settings."""
    platform = platform_of(db, env)
    if platform is None:
        raise Conflict("This is not an Android or iOS environment.")
    chosen = settings_of(db, env)
    device = chosen.device if chosen else None
    if chosen and chosen.installed_app_id and not build_id:
        target = MobileTarget(platform, chosen.installed_app_id, device=device)
    else:
        stmt = select(MobileBuild).where(MobileBuild.application_id == env.application_id)
        if wanted := build_id or (chosen and chosen.build_id):
            stmt = stmt.where(MobileBuild.id == wanted)
        build = db.scalar(stmt.order_by(MobileBuild.id.desc()).limit(1))
        if build is None:
            raise Conflict("There is no build to test. Upload one, or name an app that is on the device already.")
        target = MobileTarget(platform, build.app_id, build.id, build.evidence_id, build.version_name, device)
    if target.app_id not in env.allowed_apps:
        raise Conflict(f"{target.app_id} is not one of the environment's allowed apps.")
    return target


def target_for_run(db: Session, run: TestRun, env: Environment) -> MobileTarget:
    """A run stays on one build, also when a newer one is uploaded meanwhile. A failure that is repeated on another
    build would say nothing."""
    target = target_of(db, env, build_id=run.summary.get("mobile_build_id"))
    if target.build_id and "mobile_build_id" not in run.summary:
        run.summary = {**run.summary, "mobile_build_id": target.build_id}
        run.application_version = run.application_version or target.version[:120] or None
        db.flush()
    return target


def agent_problem(db: Session, env: Environment, operation: Operation) -> str | None:
    """Why no worker would ever take the job. Cloud workers have no devices."""
    agent = db.get(WorkerAgent, env.agent_id) if env.agent_id else None
    desktop = operation == Operation.DESKTOP_DISCOVER
    if agent is None:
        return ("Tests of a desktop app need an environment connected to a local agent." if desktop else
                "Mobile tests need an environment connected to a local agent that has a device.")
    if agent.revoked_at:
        return f"The local agent {agent.name} was revoked."
    if operation not in agent.operations:
        return (f"The local agent {agent.name} may not control desktop apps, or is too old. Allow it in the OmniQA app, or start it "
                "with --desktop." if desktop else f"The local agent {agent.name} does not run mobile tests. Start it with --mobile.")
    return None


def block_reason(db: Session, env: Environment, adapter: str) -> str | None:
    """For a scenario with a mobile adapter: why it cannot run in this environment."""
    if platform_of(db, env) != adapter:
        return f"This scenario needs an {PLATFORMS[adapter]} environment."
    if problem := agent_problem(db, env, Operation.MOBILE_EXECUTE_SCENARIO):
        return problem
    try:
        target_of(db, env)
    except Conflict as e:
        return e.message
    return None


def belongs_elsewhere(platform: str | None, env: Environment, spec: ScenarioSpec) -> bool:
    """A project can hold a web app, desktop and mobile apps. A run leaves out the scenarios of the others."""
    if spec.adapter in (*PLATFORMS, "desktop"):
        apps = {s.do.app for s in spec.steps if isinstance(s.do, LaunchApp)}
        return (platform or "desktop") != spec.adapter or not apps <= set(env.allowed_apps)
    return not env.base_url
