"""repair.verify: does the patch apply, what does the project's own test suite say before and after it, and is the original
failure gone when the scenario is repeated?"""

import time
from pathlib import Path

from omniqa_contracts.enums import EvidenceType, ExecutionResultStatus, FailureClassification
from omniqa_contracts.protocol import RepairVerifyResult

from ..errors import WorkerError
from ..repo.source import copy_tree, open_source
from .docker import PROXY_IMAGE, DockerSandbox
from .patch import PatchRejected, apply_patch, weakening
from .plan import JEST, JUNIT, NoTestSuite, Plan, make_plan
from .plan_compiled import GO_REPORT
from .replay import NotReplayed, replay, unsupported
from .results import (
    MAX_REPORT_BYTES,
    Suite,
    compare,
    parse_cargo,
    parse_go,
    parse_jest,
    parse_junit,
    parse_pytest_text,
    parse_trx,
)

SUITE_SECONDS = 600
PREPARE_SECONDS = 180


class InstallFailed(WorkerError):
    classification = FailureClassification.ENVIRONMENT_FAILURE


def verify_repair(ctx) -> dict:
    started = time.monotonic()
    spec = ctx.input
    try:
        # First, so that a worker without Docker never fetches customer code it cannot test.
        with DockerSandbox(ctx.check_cancelled) as box:
            root, _commit = open_source(ctx, spec.source)
            before, after = ctx.workdir / "before", ctx.workdir / "after"
            copy_tree(root, before)
            copy_tree(root, after)
            result = RepairVerifyResult(patch_applied=False, sandbox=box.description)
            try:
                paths = apply_patch(after, spec.patch)
            except PatchRejected as e:
                result.error = str(e)
                return result.model_dump(mode="json")
            result.patch_applied = True
            ctx.event("repair.patch_applied", f"The patch changes {len(paths)} file(s)", paths=paths[:50])
            try:
                # Planned from the patched tree: a repair may add a dependency.
                plan = make_plan(after, spec.test_command, need_tests=spec.replay is None)
            except NoTestSuite as e:
                result.error = str(e)
                return result.model_dump(mode="json")
            return _verify(ctx, box, plan, before, after, result).model_dump(mode="json")
    finally:
        ctx.meter("sandbox_seconds", time.monotonic() - started)


def _verify(ctx, box: DockerSandbox, plan: Plan, before: Path, after: Path, result: RepairVerifyResult):
    box.memory, box.pids = plan.memory, plan.pids
    box.pull(plan.image, *([PROXY_IMAGE] if plan.install else []))
    deps = box.volume(plan.image, plan.install_files, folder="in")
    if plan.install:
        ctx.event("repair.installing", "Installing dependencies in the sandbox")
        _install(ctx, box, plan, deps)

    def fresh(tree: Path) -> str:
        """A copy of the project that no program has touched yet."""
        volume = box.volume(plan.image, tree, folder="src", link=("node_modules", "/deps/node_modules"))
        script = "mkdir -p /work/tmp && touch /work/.started" + (f" && {plan.prepare}" if plan.prepare else "")
        code, output = box.run(plan.image, ["sh", "-c", script], mounts={volume: "/work", deps: "/deps:ro"}, cwd="/work/src",
                               env=plan.env, network="none", timeout=min(PREPARE_SECONDS, max(ctx.remaining_seconds(), 1)))
        if code != 0:
            raise InstallFailed(f"Preparing the project in the sandbox failed: {output[-300:]}")
        return volume

    def suite(tree: Path, label: str) -> Suite:
        ctx.event("repair.testing", f"Running the test suite: {label}")
        volume = fresh(tree)
        code, output = box.run(plan.image, plan.test, mounts={volume: "/work", deps: "/deps:ro"}, cwd="/work/src",
                               env=plan.env, network="none", timeout=min(SUITE_SECONDS, max(ctx.remaining_seconds(), 1)))
        s = Suite(exit_code=code, timed_out=code is None)
        _read_results(box, plan, volume, output, s)
        ctx.upload(EvidenceType.TEST_OUTPUT, output or "(no output)", "text/plain", f"Test output, {label}")
        return s

    if plan.test:
        _suites(ctx, plan, suite, before, after, result)
    _replay(ctx, plan, box, deps, fresh, before, after, result)
    return result


def _suites(ctx, plan: Plan, suite, before: Path, after: Path, result: RepairVerifyResult) -> None:
    base = suite(before, "without the patch") if ctx.input.baseline_first else None
    patched = suite(after, "with the patch")
    result.new_failures, result.fixed, missing = compare(base, patched)
    result.baseline = base.summary() if base else None
    result.patched = patched.summary() | {
        "missing_tests": missing[:200], "warnings": weakening(ctx.input.patch), "notes": plan.notes,
        "command": plan.test, "image": plan.image}
    if patched.timed_out:
        result.error = "The test suite did not finish in time."
    elif not patched.parsed and patched.exit_code != 0:
        result.error = f"The test suite did not produce results (exit code {patched.exit_code})."
    elif not patched.parsed:
        result.patched["notes"] = [*plan.notes, "Individual test results are not available."]


def _read_results(box: DockerSandbox, plan: Plan, volume: str, output: str, s: Suite) -> None:
    if plan.report in ("junit-files", "trx"):
        for data in box.read_reports(plan.image, volume, plan.reports, 4 * MAX_REPORT_BYTES):
            (parse_trx if plan.report == "trx" else parse_junit)(data, s)
    elif plan.report == "cargo":
        parse_cargo(output, s)
    elif plan.report:
        path, parse = {"jest": (JEST, parse_jest), "junit": (JUNIT, parse_junit), "go": (GO_REPORT, parse_go)}[plan.report]
        parse(box.read_file(plan.image, volume, path, MAX_REPORT_BYTES), s)
    if not s.parsed and "pytest" in " ".join(plan.test):
        parse_pytest_text(output, s)


def _replay(ctx, plan: Plan, box: DockerSandbox, deps: str, fresh, before: Path, after: Path, result: RepairVerifyResult) -> None:
    """First without the patch, where the scenario has to fail, or else a pass with the patch would show nothing."""
    target = ctx.input.replay
    if target is None:
        return
    if reason := unsupported(target):
        result.replay_note = reason
        return
    label = "without the patch"
    try:
        result.replay_before = replay(ctx, box, plan, fresh(before), deps, target, label)
        if result.replay_before.status == ExecutionResultStatus.BLOCKED:
            result.replay_note = f"The scenario could not finish {label}: {result.replay_before.summary}"
            return
        label = "with the patch"
        result.replay = replay(ctx, box, plan, fresh(after), deps, target, label)
        if result.replay.status == ExecutionResultStatus.BLOCKED:
            result.replay_note = f"The scenario could not finish {label}: {result.replay.summary}"
    except (NotReplayed, InstallFailed) as e:
        result.replay_note = f"The scenario was not repeated {label}: {e}"


def _install(ctx, box: DockerSandbox, plan: Plan, deps: str) -> None:
    network, proxy = box.registry_network(plan.registries)
    log = []
    for argv in plan.install:
        # npm installs beside package.json, and /deps/node_modules is where the test stage looks
        npm = argv[0] == "npm"
        argv = ["sh", "-c", 'cp in/package*.json . && exec "$@"', "sh", *argv] if npm else argv
        code, output = box.run(plan.image, argv, mounts={deps: "/deps"}, cwd="/deps" if npm else "/deps/in",
                               env={**plan.env, **plan.install_env, **proxy}, network=network,
                               timeout=min(plan.install_seconds, max(ctx.remaining_seconds(), 1)))
        log.append(output)
        if code != 0:
            ctx.upload(EvidenceType.TEST_OUTPUT, "\n".join(log), "text/plain", "Dependency installation")
            reason = "took too long" if code is None else f"failed with exit code {code}"
            raise InstallFailed(f"Installing the project's dependencies {reason}. See the installation log.")
