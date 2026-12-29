"""omniqa: start runs from a terminal or CI, read reports, and run the local agent.

Exit codes: 0 passed, 1 quality gate failed, 2 no verdict (cancelled, incomplete or timed out), 3 usage or API error.
"""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Annotated, Any

import httpx
import typer
from omniqa_contracts.enums import TERMINAL_RUN, Operation

app = typer.Typer(no_args_is_help=True, add_completion=False, help="OmniQA command line")
FAILED, NO_VERDICT, ERROR = 1, 2, 3

ApiUrl = Annotated[str, typer.Option(envvar="OMNIQA_API_URL", help="Address of the OmniQA API")]
DEFAULT_URL = "http://127.0.0.1:8400"


def stop(message: str, code: int = ERROR) -> typer.Exit:
    typer.secho(message, err=True, fg="red")
    return typer.Exit(code)


class Api:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None, key: str = ""):
        key = key or os.environ.get("OMNIQA_API_KEY", "")
        if not key:
            raise stop("Set OMNIQA_API_KEY to an API key of your organization.")
        self.http = httpx.Client(base_url=url.rstrip("/") + "/api/v1", timeout=60, transport=transport,
                                 headers={"Authorization": f"Bearer {key}"})

    def call(self, method: str, path: str, **kw: Any) -> httpx.Response:
        attempts = 5 if method == "GET" else 1
        for attempt in range(attempts):
            try:
                r = self.http.request(method, path, **kw)
            except httpx.TransportError as e:
                if attempt == attempts - 1:
                    raise stop(f"The OmniQA API is not reachable: {e}") from None
            else:
                if r.status_code < 400:
                    return r
                if r.status_code not in (429, 502, 503, 504) or attempt == attempts - 1:
                    try:
                        message = r.json()["error"]["message"]
                    except (ValueError, KeyError, TypeError):
                        message = f"status {r.status_code}"
                    raise stop(f"OmniQA refused the request: {message}")
            time.sleep(2**attempt)
        raise AssertionError


def verdict(run: dict[str, Any]) -> int:
    gate = run.get("gate") or {}
    if run["status"] in ("failed", "cancelled"):
        return NO_VERDICT
    if "passed" in gate and gate["passed"] is not None:
        return 0 if gate["passed"] else FAILED
    return 0 if run["status"] == "completed" else NO_VERDICT


def show(run: dict[str, Any]) -> None:
    code = verdict(run)
    typer.echo(f"Run {run['id']}: {run['status']}" + (f" ({run['status_detail']})" if run.get("status_detail") else ""))
    for rule in (run.get("gate") or {}).get("rules", []):
        if isinstance(rule, dict):
            name = rule.get("title") or rule.get("name") or rule.get("key") or rule.get("rule") or "rule"
            typer.echo(f"  {'pass' if rule.get('passed') else 'FAIL'}  {name}  {rule.get('detail') or ''}".rstrip())
    text = {0: ("Quality gate passed", "green"), FAILED: ("Quality gate failed", "red"),
            NO_VERDICT: ("The run did not finish completely, so there is no verdict", "yellow")}[code]
    typer.secho(text[0], fg=text[1])


@app.command()
def run(
    project: Annotated[str, typer.Option(help="Project id")],
    environment: Annotated[str, typer.Option(help="Environment id")],
    kind: Annotated[str, typer.Option(help="full, discovery, regression, targeted or verify")] = "full",
    repository: Annotated[str | None, typer.Option(help="Repository id")] = None,
    commit: Annotated[str | None, typer.Option(help="Commit to test")] = None,
    branch: Annotated[str | None, typer.Option()] = None,
    pull_request: Annotated[int | None, typer.Option()] = None,
    changed_file: Annotated[list[str] | None, typer.Option(help="Changed path, repeatable: selects affected tests")] = None,
    app_version: Annotated[str | None, typer.Option(help="Version of the deployed application")] = None,
    wait: Annotated[bool, typer.Option(help="Wait for the result and exit by the quality gate")] = True,
    timeout_minutes: Annotated[int, typer.Option(min=1)] = 60,
    api_url: ApiUrl = DEFAULT_URL,
) -> None:
    """Start a test run."""
    api = Api(api_url)
    config = {k: v for k, v in {"changed_files": changed_file, "application_version": app_version}.items() if v}
    body = {"environment_id": environment, "kind": kind, "repository_id": repository, "commit_sha": commit,
            "branch": branch, "pull_request": pull_request, "config": config}
    current = api.call("POST", f"/projects/{project}/test-runs", json={k: v for k, v in body.items() if v is not None}).json()
    typer.echo(f"Started run {current['id']}")
    if not wait:
        return
    end, shown, asked = time.monotonic() + timeout_minutes * 60, "", False
    while current["status"] not in TERMINAL_RUN:
        if time.monotonic() >= end:
            raise stop(f"Run {current['id']} is still {current['status']} after {timeout_minutes} minutes.", NO_VERDICT)
        if current["status"] != shown:
            shown = current["status"]
            typer.echo(f"  {shown}")
        if current.get("needs_approval") and not asked:
            asked = True
            typer.secho("  This run needs approval in OmniQA before it starts.", fg="yellow")
        time.sleep(5)
        current = api.call("GET", f"/test-runs/{current['id']}").json()
    show(current)
    raise typer.Exit(verdict(current))


@app.command()
def report(
    run_id: Annotated[str, typer.Argument()],
    format: Annotated[str, typer.Option(help="json, html, csv, junit, sarif or pdf")] = "json",
    output: Annotated[Path | None, typer.Option(help="File to write; standard output if absent")] = None,
    gate: Annotated[bool, typer.Option(help="Exit with 1 when the quality gate failed")] = True,
    api_url: ApiUrl = DEFAULT_URL,
) -> None:
    """Download the report of a run."""
    api = Api(api_url)
    if format == "pdf" and output is None:
        raise stop("Choose a file for a PDF with --output.")
    body = api.call("GET", f"/test-runs/{run_id}/report", params={"format": format}).content
    current = api.call("GET", f"/test-runs/{run_id}").json()
    if output:
        output.write_bytes(body)
        typer.echo(f"Saved {output}")
        show(current)
    else:
        typer.echo(body.decode("utf-8"))
    if gate:
        raise typer.Exit(verdict(current))


@app.command()
def agent(
    path: Annotated[list[Path] | None, typer.Option(exists=True, file_okay=False, help="Folder OmniQA may read, repeatable")] = None,
    desktop: Annotated[bool, typer.Option(help="Allow tests that control desktop apps on this computer")] = False,
    mobile: Annotated[bool, typer.Option(help="Allow tests on Android devices and iOS simulators of this computer")] = False,
    repair: Annotated[bool, typer.Option(help="Allow proposed fixes to be tested here in Docker")] = False,
    database: Annotated[bool, typer.Option(help="Allow read-only checks of databases this computer can reach")] = False,
    name: Annotated[str | None, typer.Option(help="Name shown in OmniQA")] = None,
    browser: Annotated[str, typer.Option(help="chromium, firefox or webkit")] = "chromium",
    with_app: Annotated[bool, typer.Option(hidden=True, help="Stop when standard input closes")] = False,
    api_url: ApiUrl = DEFAULT_URL,
) -> None:
    """Run the local agent, which tests applications that only this computer can reach.

    It only makes outbound connections. The token comes from OMNIQA_AGENT_TOKEN or a prompt.
    """
    from omniqa_worker.config import CLOUD_OPERATIONS, WorkerConfig
    from omniqa_worker.runtime import Worker

    token = os.environ.get("OMNIQA_AGENT_TOKEN") or typer.prompt("Agent token", hide_input=True)
    operations = [*CLOUD_OPERATIONS, Operation.REPOSITORY_ANALYZE, Operation.SECURITY_SCAN, Operation.PERFORMANCE_LOAD]
    if desktop:
        operations += [Operation.DESKTOP_EXECUTE_SCENARIO, Operation.DESKTOP_DISCOVER]
    if mobile:
        operations += [Operation.MOBILE_EXECUTE_SCENARIO, Operation.MOBILE_DISCOVER]
    if repair:
        operations.append(Operation.REPAIR_VERIFY)
    if database:
        operations.append(Operation.DATABASE_CHECK)
    options = {"name": name} if name else {}
    worker = Worker(WorkerConfig(api_url=api_url, token=token, operations=operations, local_paths=path or [],
                                 browser=browser, **options))
    presses = 0

    def interrupt(*_: Any) -> None:
        nonlocal presses
        presses += 1
        if presses > 1:
            worker.abort()
        else:
            typer.echo("Finishing the current job. Press Ctrl-C again to cancel it.")
            worker.stop()

    for s in (signal.SIGINT, signal.SIGTERM):
        signal.signal(s, interrupt)
    if with_app:  # the desktop app started this. When it ends, even by a crash, nobody is left to show what happens here
        def follow() -> None:
            sys.stdin.read()
            worker.stop()
            worker.abort()

        threading.Thread(target=follow, daemon=True).start()
    typer.echo(f"Agent connected to {api_url}. Shared folders: {', '.join(map(str, path or [])) or 'none'}")
    worker.run_forever()


@app.command()
def mcp(
    read_only: Annotated[bool, typer.Option(help="The agent may look, but not add tests or start runs")] = False,
    settings: Annotated[Path | None, typer.Option(help="JSON file with `url` and `key`, instead of the environment. Keep it private")] = None,
    api_url: ApiUrl = DEFAULT_URL,
) -> None:
    """Let an AI agent such as Claude Code, opencode or Antigravity work with OmniQA. The agent starts this command itself."""
    from .mcp import serve

    if settings is None:
        api = Api(api_url)
    else:
        try:
            given = json.loads(settings.read_text("utf-8"))
            api = Api(given["url"], key=given["key"])
        except (OSError, ValueError, KeyError, TypeError):
            raise stop("Claude is not connected to OmniQA any more. Connect it again in the OmniQA app.") from None
    serve(api.http, read_only=read_only)


@app.command()
def install_browser(
    browser: Annotated[str, typer.Option(help="chromium, firefox or webkit")] = "chromium",
) -> None:
    """Download the browser that the tests run in. It is separate from the browsers you use."""
    from playwright._impl._driver import compute_driver_executable, get_driver_env

    if browser not in ("chromium", "firefox", "webkit"):
        raise stop("Choose chromium, firefox or webkit.")
    small = ["--only-shell"] if browser == "chromium" else []
    done = subprocess.run([*compute_driver_executable(), "install", *small, browser], env=get_driver_env(), check=False)  # noqa: S603
    raise typer.Exit(ERROR if done.returncode else 0)


@app.command(hidden=True)
def check_install() -> None:
    """For the packaged app: loads everything that is otherwise loaded only when a job needs it."""
    import importlib
    import pkgutil
    from pathlib import Path as File

    import omniqa_worker
    from omniqa_worker.browser.audit import axe_source
    from omniqa_worker.repo import languages
    from playwright._impl._driver import compute_driver_executable

    for module in pkgutil.walk_packages(omniqa_worker.__path__, "omniqa_worker."):
        if not module.name.endswith("__main__"):
            importlib.import_module(module.name)
    for name in languages._MODULES:
        languages.parse(name, b"x")
    missing = [f for f in compute_driver_executable() if not File(f).exists()]
    if missing or len(axe_source()) < 1000:
        raise stop(f"Incomplete: {missing}")
    typer.echo("complete")


if __name__ == "__main__":
    app()
