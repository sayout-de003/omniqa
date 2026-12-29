"""Runs the mobile worker's handlers without a control plane."""

import time
from pathlib import Path
from types import SimpleNamespace

from omniqa_contracts.protocol import (
    Account,
    JobPolicy,
    MobileDiscoverInput,
    MobileScenarioInput,
    ScenarioResult,
)

APP = "dev.omniqa.sample"
PASSWORD = "Tr0ub4dor-7"


def _context(platform: str, build: str, tmp_path: Path, given, **policy):
    uploads = []

    def upload(**meta):
        uploads.append(meta)
        return f"ev_{len(uploads)}"

    started = time.monotonic()
    return SimpleNamespace(
        input=given, workdir=tmp_path, usage={}, uploads=uploads, upload=upload,
        policy=JobPolicy(network={"allowed_hosts": []}, **({"allowed_apps": [APP]} | policy)),
        accounts=[Account(role="clerk", username="ann", password=PASSWORD)],
        download=lambda _id: Path(build).read_bytes(), check_cancelled=lambda: None,
        remaining_seconds=lambda: 900 - (time.monotonic() - started),
        upload_json=lambda type, value, label="": upload(type=type, data=value.model_dump_json(), label=label),
        event=lambda *a, **k: print(a, k), live=SimpleNamespace(show=lambda *a, **k: None))


def run(platform: str, build: str, tmp_path: Path, *steps, video: bool = False, **spec):
    from omniqa_worker.mobile.handler import execute_scenario

    ctx = _context(platform, build, tmp_path, MobileScenarioInput(
        base_url="", scenario_execution_id="exec_1", platform=platform, app_id=APP, build_evidence_id="b", record_video=video,
        scenario={"key": "k", "title": "Greeter", "category": "functional", "adapter": platform, "steps": [
            step("Start", "launch_app", {"kind": "app_running"}, app=APP), *steps], **spec}))
    result = ScenarioResult.model_validate(execute_scenario(ctx))
    print(result.model_dump_json(indent=1))
    return result, ctx.uploads


def discover(platform: str, build: str, tmp_path: Path, **policy):
    from omniqa_worker.mobile.explore import discover as handler

    ctx = _context(platform, build, tmp_path, MobileDiscoverInput(platform=platform, app_id=APP, build_evidence_id="b"), **policy)
    handler(ctx)
    return ctx.uploads[-1]["data"]


def step(title, action, *assertions, **do):
    return {"title": title, "do": {"action": action, **do}, "assertions": list(assertions)}


def tap(name, *assertions):
    return step(f"Tap {name}", "click", *assertions, target={"role": "button", "name": name})


def device(do, *assertions, value=""):
    return step(do, "device", *assertions, do=do, value=value)


def sees(text):
    return {"kind": "text_visible", "value": text}
