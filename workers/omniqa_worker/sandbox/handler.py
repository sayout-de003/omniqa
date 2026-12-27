"""repair.verify: does the patch apply, and what does the project's own test suite say before and after it?"""

import time
from pathlib import Path

from omniqa_contracts.enums import EvidenceType, FailureClassification
from omniqa_contracts.protocol import RepairVerifyResult

from ..errors import WorkerError
from ..repo.source import copy_tree, open_source
from .docker import DockerSandbox
from .patch import PatchRejected, apply_patch, weakening
from .plan import JEST, JUNIT, NoTestSuite, Plan, make_plan
from .results import MAX_REPORT_BYTES, Suite, compare, parse_jest, parse_junit, parse_pytest_text

INSTALL_SECONDS = 240
SUITE_SECONDS = 600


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
                plan = make_plan(after, spec.test_command)
            except NoTestSuite as e:
                result.error = str(e)
                return result.model_dump(mode="json")
            return _verify(ctx, box, plan, before if spec.baseline_first else None, after, result).model_dump(mode="json")
    finally:
        ctx.meter("sandbox_seconds", time.monotonic() - started)


def _verify(ctx, box: DockerSandbox, plan: Plan, before: Path | None, after: Path, result: RepairVerifyResult):
    box.pull(plan.image, *([] if not plan.install else ["python:3.12-slim"]))
    deps = box.volume(plan.image, plan.install_files, folder="in")
    if plan.install:
        ctx.event("repair.installing", "Installing dependencies in the sandbox")
        _install(ctx, box, plan, deps)

    def suite(tree: Path, label: str) -> Suite:
        ctx.event("repair.testing", f"Running the test suite: {label}")
        volume = box.volume(plan.image, tree, folder="src", link=("node_modules", "/deps/node_modules"))
        code, output = box.run(plan.image, plan.test, mounts={volume: "/work", deps: "/deps:ro"}, cwd="/work/src",
                               env=plan.env, network="none", timeout=min(SUITE_SECONDS, max(ctx.remaining_seconds(), 1)))
        s = Suite(exit_code=code, timed_out=code is None)
        if plan.report:
            data = box.read_file(plan.image, volume, JEST if plan.report == "jest" else JUNIT, MAX_REPORT_BYTES)
            (parse_jest if plan.report == "jest" else parse_junit)(data, s)
        if not s.parsed and "pytest" in " ".join(plan.test):
            parse_pytest_text(output, s)
        ctx.upload(EvidenceType.TEST_OUTPUT, output or "(no output)", "text/plain", f"Test output, {label}")
        return s

    base = suite(before, "without the patch") if before else None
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
    return result


def _install(ctx, box: DockerSandbox, plan: Plan, deps: str) -> None:
    network, proxy = box.registry_network(plan.registries)
    log = []
    for argv in plan.install:
        # npm installs beside package.json, and /deps/node_modules is where the test stage looks
        npm = argv[0] == "npm"
        argv = ["sh", "-c", 'cp in/package*.json . && exec "$@"', "sh", *argv] if npm else argv
        code, output = box.run(plan.image, argv, mounts={deps: "/deps"}, cwd="/deps" if npm else "/deps/in",
                               env={**plan.env, "PATH": "/usr/local/bin:/usr/bin:/bin", **proxy}, network=network,
                               timeout=min(INSTALL_SECONDS, max(ctx.remaining_seconds(), 1)))
        log.append(output)
        if code != 0:
            ctx.upload(EvidenceType.TEST_OUTPUT, "\n".join(log), "text/plain", "Dependency installation")
            reason = "took too long" if code is None else f"failed with exit code {code}"
            raise InstallFailed(f"Installing the project's dependencies {reason}. See the installation log.")
