"""Claude Code as the brain of a benchmark run, as a customer would connect it: through MCP, with the limited key of the app.

It gets the tools of OmniQA and, when the mode has source, may read the copy of the application, and nothing else. It is not told that
defects were seeded, and it cannot reach the checkout with the manifests: no shell, no web, and file tools that stay in its folder.
It uses ANTHROPIC_API_KEY, which costs money, so --budget limits every run.
"""

import json
import os
import subprocess
from pathlib import Path
from typing import Any

MAY = ["projects:read", "projects:write", "environments:manage", "scenarios:write", "runs:execute", "reports:read"]
TASK = ("Use OmniQA to test the project {project}. Its environment is {environment}. Call testing_guide with role `lead` and follow it from start "
        "to end. A full run has just finished. Nobody will answer questions now, so go on with stated assumptions. Every kind of test is allowed: this is a "
        "disposable copy. Wait for the runs that you start, and give every finding of severity medium or higher to the checker before you report.")


def command(task: str, config: Path, *, source: bool, model: str, budget: float) -> list[str]:
    """Without a shell or the web. `--restricted` keeps the file tools inside the working directory."""
    return ["claude", "-p", task, "--bare", "--restricted", "--strict-mcp-config", "--mcp-config", str(config),
            "--tools", "Agent,Read,Grep,Glob" if source else "Agent", "--allowedTools", "mcp__omniqa", "--permission-mode", "dontAsk",
            "--max-budget-usd", str(budget), "--output-format", "json", "--no-session-persistence", *(["--model", model] if model else [])]


def answer(out: str) -> dict[str, Any]:
    """The last JSON object of the output, or what went wrong."""
    try:
        found = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"is_error": True, "result": f"No answer that can be read: {out[-500:]}"}
    return found if isinstance(found, dict) else {"is_error": True, "result": str(found)[:500]}


def work(ids: dict[str, str], *, api_url: str, key: str, anthropic_key: str, folder: Path, private: Path, source: bool, model: str, budget: float,
         minutes: float, log: Path) -> dict[str, Any]:
    settings, config = private / "claude.json", private / "mcp.json"
    settings.write_text(json.dumps({"url": api_url, "key": key}))
    settings.chmod(0o600)
    config.write_text(json.dumps({"mcpServers": {"omniqa": {"command": "omniqa", "args": ["mcp", "--settings", str(settings)]}}}))
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "TMPDIR") if k in os.environ} | {
        "ANTHROPIC_API_KEY": anthropic_key, "DISABLE_AUTOUPDATER": "1"}
    task = TASK.format(project=ids["project"], environment=ids["environment"])
    stopped = False
    try:
        p = subprocess.run(command(task, config, source=source, model=model, budget=budget), cwd=folder, env=env, capture_output=True, text=True,
                           timeout=minutes * 60)
        out, errors = p.stdout, p.stderr
    except subprocess.TimeoutExpired as e:
        stopped = True
        out, errors = ((x or b"").decode("utf-8", "replace") if not isinstance(x, str) else x for x in (e.stdout, e.stderr))
    log.write_text(f"{out}\n{errors}".replace(anthropic_key, "[key]").replace(key, "[key]"))
    said = {"is_error": False, "result": "Stopped at the time limit"} if stopped else answer(out)
    return {"failed": bool(said.get("is_error")), "stopped": stopped, "cost_usd": said.get("total_cost_usd"),
            "report": str(said.get("result") or "")[:20_000].replace(key, "[key]")}


def kept(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What is left when the findings go that the checker holds for no defect. In the product a person decides this."""
    def leaning(f: dict[str, Any]) -> str:
        return next(iter((f.get("verification") or {}).get("reviews", [])), {}).get("leaning", "")

    return [f for f in findings if leaning(f) != "not_a_defect"]
