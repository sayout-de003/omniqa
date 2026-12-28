"""Uses a deployed OmniQA the way a customer does. Python's standard library only.

    smoke.py discover --base http://127.0.0.1:5273 --app http://shop.example:8600 --state state.json
    smoke.py connect  --base ... --app https://example.com                the first part of it: no discovery
    smoke.py recheck  --base ... --state state.json     after a restore: the same data must be there
    smoke.py outage   --base ... --state state.json     Redis is down: the API must still answer quickly
    smoke.py latency  --base ... --state state.json --out latency.json

`latency` reads through the public address, and runs the command in OMNIQA_METRICS_COMMAND to get the API's own histogram.
It reports numbers and whether the targets of the PRD, section 15, were met on this machine. Only failed requests make it
fail: a shared CI runner says little about production.
"""

import argparse
import json
import math
import os
import re
import secrets
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from http.cookies import SimpleCookie
from pathlib import Path

READ_TARGET_MS, DISPATCH_TARGET_S = 300, 5
ENDED = {"completed", "partial", "failed", "cancelled"}


class Client:
    def __init__(self, base: str, state: dict):
        self.base, self.state = base.rstrip("/"), state

    def __call__(self, method: str, path: str, body: dict | None = None, *, raw: bool = False):
        headers = {"Content-Type": "application/json", "X-OmniQA-CSRF": "1"}
        if self.state.get("session"):
            headers["Cookie"] = f"omniqa_session={self.state['session']}"
        if self.state.get("organization"):
            headers["X-Organization-Id"] = self.state["organization"]
        request = urllib.request.Request(f"{self.base}/api/v1{path}", method=method, headers=headers,  # noqa: S310
                                         data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(request, timeout=30) as r:  # noqa: S310
                data = r.read()
                for header in r.headers.get_all("Set-Cookie") or []:
                    if cookie := SimpleCookie(header).get("omniqa_session"):
                        self.state["session"] = cookie.value
        except urllib.error.HTTPError as e:
            raise SystemExit(f"{method} {path}: {e.code} {e.read()[:1000].decode(errors='replace')}") from None
        return data if raw else json.loads(data) if data else None


def wait(what: str, seconds: float, ask):
    deadline = time.monotonic() + seconds
    while (answer := ask()) is None:
        if time.monotonic() > deadline:
            raise SystemExit(f"{what} took longer than {seconds:.0f} s")
        time.sleep(2)
    return answer


def check_environment(api: Client, state: dict) -> None:
    api("POST", f"/environments/{state['environment']}/check")

    def ask():
        env = api("GET", f"/environments/{state['environment']}")
        return env if env["state"] in ("ready", "unreachable") else None

    env = wait("The connection check", 90, ask)
    if env["state"] != "ready":
        raise SystemExit(f"The worker cannot reach the application: {env['state_detail']}")


def connect(api: Client, state: dict, app: str) -> None:
    api("POST", "/auth/register", {"email": f"smoke-{secrets.token_hex(4)}@example.com", "name": "Smoke",
                                    "password": secrets.token_urlsafe(24)})
    state["organization"] = api("POST", "/organizations", {"name": "Smoke test"})["id"]
    project = state["project"] = api("POST", "/projects", {"name": "Stockroom"})["id"]
    state["environment"] = api("POST", f"/projects/{project}/environments", {"name": "staging", "base_url": app})["id"]
    check_environment(api, state)
    print("The cloud worker reaches the application")


def discover(api: Client, state: dict, app: str) -> None:
    connect(api, state, app)
    project = state["project"]
    # The documented account of the sample app's README.
    api("POST", f"/environments/{state['environment']}/accounts",
        {"role": "admin", "username": "admin@stockroom.test", "password": "Stockroom-admin-1"})
    run = state["run"] = api("POST", f"/projects/{project}/discovery", {"environment_id": state["environment"]})["run_id"]

    def ask():
        found = api("GET", f"/test-runs/{run}")
        return found if found["status"] in ENDED else None

    done = wait("The discovery", 900, ask)
    print(json.dumps({"status": done["status"], "detail": done["status_detail"], "summary": done["summary"]}, indent=1)[:4000])
    if done["status"] not in ("completed", "partial"):
        raise SystemExit(f"The discovery ended as {done['status']}: {done['status_detail']}")
    features = api("GET", f"/projects/{project}/features?limit=200")["items"]
    evidence = api("GET", f"/test-runs/{run}/evidence?limit=200")["items"]
    pictures = [e for e in evidence if e["mime_type"] == "image/png"]
    if not features or not pictures:
        raise SystemExit(f"The discovery stored {len(features)} features and {len(pictures)} screenshots")
    state["evidence"], state["features"] = pictures[0]["id"], len(features)
    if not api("GET", f"/evidence/{state['evidence']}/content", raw=True).startswith(b"\x89PNG"):
        raise SystemExit("The stored screenshot is not a picture")
    for kind in ("features", "release"):
        if not api("GET", f"/projects/{project}/reports/{kind}?format=pdf", raw=True).startswith(b"%PDF-"):
            raise SystemExit(f"The {kind} report is not a PDF")
    print(f"{len(features)} features, {len(evidence)} pieces of evidence")


def recheck(api: Client, state: dict) -> None:
    features = api("GET", f"/projects/{state['project']}/features?limit=200")["items"]
    if len(features) != state["features"]:
        raise SystemExit(f"{len(features)} features instead of {state['features']}")
    # The API compares the content with its checksum before it answers.
    if not api("GET", f"/evidence/{state['evidence']}/content", raw=True).startswith(b"\x89PNG"):
        raise SystemExit("The screenshot is gone")
    # A new discovery decrypts the stored account, so it needs the same master key; a check needs a working queue.
    check_environment(api, state)
    print("The data is there and jobs run")


def outage(api: Client, state: dict) -> None:
    for _ in range(3):
        started = time.monotonic()
        api("GET", f"/projects/{state['project']}")
        check_environment(api, state)
        print(f"answered; a full check took {time.monotonic() - started:.1f} s")


# ---------------------------------------------------------------- latency
def percentile(values: list[float], p: float) -> float:
    """Nearest rank: always a value that was measured."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * p / 100) - 1)]


def histogram(text: str, name: str) -> dict[float, float]:
    """Cumulative bucket counts of a Prometheus histogram, summed over all its labels."""
    out: dict[float, float] = defaultdict(float)
    for le, n in re.findall(rf'^{name}_bucket{{[^}}]*le="([^"]+)"[^}}]*}} (\S+)$', text, re.M):
        out[float(le)] += float(n)
    return dict(out)


def latency(api: Client, state: dict, out: Path) -> None:
    project, run = state["project"], state["run"]
    reads = {
        "project list": "/projects", "project": f"/projects/{project}", "features": f"/projects/{project}/features",
        "scenarios": f"/projects/{project}/scenarios", "runs": f"/projects/{project}/test-runs", "run": f"/test-runs/{run}",
        "evidence list": f"/test-runs/{run}/evidence", "findings": f"/projects/{project}/findings",
    }
    times: dict[str, list[float]] = {name: [] for name in reads}
    for i in range(55):
        for name, path in reads.items():
            started = time.perf_counter()
            api("GET", path)
            if i >= 5:  # the first ones fill connection pools
                times[name].append(1000 * (time.perf_counter() - started))
    everything = [t for v in times.values() for t in v]

    def row(values: list[float]) -> dict[str, float]:
        return {"samples": len(values), **{f"p{p}_ms": round(percentile(values, p), 1) for p in (50, 95, 99)}}

    for _ in range(15):
        check_environment(api, state)
    command = shlex.split(os.environ["OMNIQA_METRICS_COMMAND"])
    text = subprocess.run(command, capture_output=True, text=True, check=True, timeout=60).stdout  # noqa: S603
    buckets = histogram(text, "omniqa_job_dispatch_seconds")
    jobs = buckets.get(float("inf"), 0)
    if not jobs:
        raise SystemExit("The API reports no dispatched job, so dispatch was not measured")
    result = {
        "where": "one shared CI runner, whole stack on one machine, one client, almost empty database",
        "reads": {"all": row(everything), **{k: row(v) for k, v in times.items()}},
        "dispatch": {"jobs": int(jobs), "within_seconds": {str(k): round(n / jobs, 4) for k, n in sorted(buckets.items())
                                                           if k != float("inf")}},
        "targets": {
            "p95 of reads below 300 ms": row(everything)["p95_ms"] < READ_TARGET_MS,
            "95% of jobs dispatched within 5 s": buckets[float(DISPATCH_TARGET_S)] / jobs >= 0.95},
        "not_measured": ["availability", "dashboard load time", "behaviour under load", "a database of realistic size"],
    }
    out.write_text(json.dumps(result, indent=1))
    lines = ["## Latency", "", f"Measured on {result['where']}.", "", "| Read | Samples | p50 ms | p95 ms | p99 ms |", "| --- | --- | --- | --- | --- |"]
    lines += [f"| {k} | {v['samples']} | {v['p50_ms']} | {v['p95_ms']} | {v['p99_ms']} |" for k, v in result["reads"].items()]
    lines += ["", f"Dispatch of {int(jobs)} jobs: " + ", ".join(
        f"{share:.0%} within {s} s" for s, share in result["dispatch"]["within_seconds"].items()), ""]
    lines += [f"- {name}: **{'met' if ok else 'not met'}** here" for name, ok in result["targets"].items()]
    lines += [f"- Not measured: {', '.join(result['not_measured'])}"]
    report = "\n".join(lines) + "\n"
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            f.write(report)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["connect", "discover", "recheck", "outage", "latency"])
    p.add_argument("--base", default="http://127.0.0.1:5273")
    p.add_argument("--app")
    p.add_argument("--state", type=Path, default=Path("smoke-state.json"))
    p.add_argument("--out", type=Path, default=Path("latency.json"))
    a = p.parse_args()
    state = json.loads(a.state.read_text()) if a.command not in ("connect", "discover") else {}
    api = Client(a.base, state)
    try:
        if a.command in ("connect", "discover"):
            {"connect": connect, "discover": discover}[a.command](api, state, a.app)
        elif a.command == "latency":
            latency(api, state, a.out)
        else:
            {"recheck": recheck, "outage": outage}[a.command](api, state)
    finally:
        a.state.touch(mode=0o600)
        a.state.write_text(json.dumps(state))


if __name__ == "__main__":
    sys.exit(main())
