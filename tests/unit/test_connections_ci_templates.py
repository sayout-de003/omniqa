"""The CI templates use only options that the CLI has, and the shell script keeps the CLI's exit code."""

import importlib.util
import os
import re
import subprocess
import time
from pathlib import Path

import pytest
import typer.main
import yaml
from omniqa.modules.hooks.service import verify
from omniqa_cli.main import app

CI = Path(__file__).parents[2] / "integrations/ci"
ENV = {"OMNIQA_API_KEY": "k", "OMNIQA_API_URL": "https://qa.example.com", "OMNIQA_PROJECT": "proj_1", "OMNIQA_ENVIRONMENT": "env_1"}


def test_every_option_in_the_script_exists():
    commands = typer.main.get_command(app).commands
    known = {c: {o for p in commands[c].params for o in (*p.opts, *p.secondary_opts)} for c in ("run", "report")}
    lines = (CI / "omniqa-ci.sh").read_text().splitlines()
    report = {o for x in lines if "omniqa report" in x for o in re.findall(r"(?<!\S)--[a-z-]+", x)}
    run = {o for x in lines if "omniqa report" not in x and not x.startswith("#") for o in re.findall(r"(?<!\S)--[a-z-]+", x)}
    assert run and run <= known["run"]
    assert report and report <= known["report"]


@pytest.mark.parametrize("path", sorted(CI.rglob("*.yml")), ids=lambda p: p.name)
def test_templates_are_yaml_and_call_the_script(path):
    assert yaml.safe_load(path.read_text())
    assert "sh .omniqa/omniqa-ci.sh" in path.read_text()


@pytest.mark.parametrize(("code", "pull"), [(0, "7"), (1, "false"), (2, ""), (3, "")])
def test_script_exits_with_the_code_of_the_run(tmp_path, code, pull):
    fake = tmp_path / "omniqa"
    fake.write_text(f'#!/bin/sh\necho "$@" >>"{tmp_path}/calls"\n[ "$1" = report ] && exit 0\necho "Started run run_01abc"\nexit {code}\n')
    fake.chmod(0o755)
    env = ENV | {"PATH": f"{tmp_path}:{os.environ['PATH']}", "OMNIQA_BRANCH": "a; touch hacked", "OMNIQA_PULL_REQUEST": pull}
    r = subprocess.run(["sh", str(CI / "omniqa-ci.sh")], cwd=tmp_path, env=env, capture_output=True, text=True)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert r.returncode == code, r.stderr
    assert not (tmp_path / "hacked").exists()
    assert ("--pull-request 7" in calls[0]) == (pull == "7") and "--pull-request false" not in calls[0]
    assert [c.split()[:2] for c in calls[1:]] == [["report", "run_01abc"]] * 2


def test_script_names_a_missing_setting(tmp_path):
    env = {k: v for k, v in ENV.items() if k != "OMNIQA_PROJECT"} | {"PATH": os.environ["PATH"]}
    r = subprocess.run(["sh", str(CI / "omniqa-ci.sh")], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode == 3 and "OMNIQA_PROJECT" in r.stderr


def test_deployment_script_signs_what_the_api_checks():
    spec = importlib.util.spec_from_file_location("deployed", CI / "omniqa-deployed.py")
    deployed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(deployed)
    body, headers = deployed.build({"OMNIQA_DEPLOY_SECRET": "s3cret", "OMNIQA_COMMIT": "a" * 40}, time.time())
    headers = {k.lower(): v for k, v in headers.items()}
    assert verify("deploy", "s3cret", body, headers)
    assert not verify("deploy", "other", body, headers)
    assert not verify("deploy", "s3cret", body + b" ", headers)
    assert not verify("deploy", "s3cret", body, headers, now=time.time() + 600)
