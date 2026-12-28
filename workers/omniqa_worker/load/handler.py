"""performance.load. Without thresholds from the customer the numbers are measurements, never defects."""

import time
from dataclasses import asdict

from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import EvidenceLevel, EvidenceType, Severity

from ..common import Placeholders
from ..errors import PolicyBlocked
from ..http_client import HttpClient, HttpLogin
from .generator import Generator, Result
from .profiles import JUDGED
from .stats import Judgement, judge

_TEXT = {
    "p95_ms": ("95% of requests finish within {limit:g} ms", "95% finished within {actual:g} ms", "slower than allowed"),
    "error_rate": ("At most {limit:.2%} of requests fail", "{actual:.2%} failed", "above the allowed error rate"),
    "min_rps": ("At least {limit:g} requests per second", "{actual:g} requests per second", "below the wanted throughput"),
}


def run(ctx) -> dict:
    task, policy = ctx.input, ctx.policy
    if policy.load is None:
        raise PolicyBlocked("Load tests are not approved for this environment")
    methods = {r.method for r in task.requests}
    if methods - {"GET"} and policy.autonomy == "observe":
        raise PolicyBlocked("This project is in Observe mode, so a load test can only send GET requests")
    if "DELETE" in methods and not policy.allow_destructive:
        raise PolicyBlocked("The load test deletes data, which is not allowed for this environment")

    auth = HttpLogin(HttpClient(ctx, task.base_url)).auth(task.role)
    headers = dict(auth.headers)
    if auth.cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in auth.cookies.items())
    account = ctx.account(task.role)
    generator = Generator(
        proxy=ctx.proxy, base_url=task.base_url, profile=task.profile, requests=task.requests, users=task.users,
        seconds=task.seconds, limits=policy.load, max_requests=policy.network.max_requests - ctx.proxy.count,
        headers=headers, fill=lambda v: Placeholders(account=account).resolve(v), check=ctx.check_cancelled,
        paused=lambda: ctx.paused, verify=not policy.network.allow_private)
    ctx.event("load.started", f"Load test ({task.profile}): up to {task.users} users for {task.seconds} seconds")
    try:
        result = generator.run()
    finally:  # what was sent is counted, also after a cancellation
        ctx.meter("load_requests", generator.result.sent)

    scope = result.stages.get(JUDGED.get(task.profile, ""), result.total)
    judged = judge(task.thresholds, scope, generator_limited=result.generator_limited)
    metrics = _metrics(task, policy.load, result, judged)
    report = ctx.upload_json(EvidenceType.LOAD_REPORT, metrics | {"timeline": [
        {"second": round(i * result.step, 1), "requests": s.requests, "errors": s.errors, "p95_ms": s.latency.percentile(95)}
        for i, s in enumerate(result.timeline)]}, f"Load test: {task.profile}")
    found = [_observation(task, j, report) for j in judged if j.passed is False]
    total = metrics["total"]
    ctx.event("load.finished", f"{total['requests']} requests, 95% within {total['p95_ms']} ms, "
              f"{total['error_rate']:.2%} failed")
    open_ = [j for j in judged if j.passed is None]
    problem = result.stopped or (f"The threshold {open_[0].metric} could not be judged. {open_[0].note}" if open_ else "")
    if not result.total.requests:
        problem = "No request was sent."
    return {"observations": [o.model_dump(mode="json") for o in found], "metrics": {"load": metrics},
            "problems": {"load": problem} if problem else {}}


def _metrics(task, limits, result: Result, judged: list[Judgement]) -> dict:
    notes = ["Failed means no answer, a 5xx status or 429. Other statuses are listed, not counted as failed."]
    if result.generator_limited:
        notes.append("The request limit or the worker's own speed held the test back, so the application may be able to "
                     "serve more than this.")
    wrong = [name for name, s in result.requests.items()
             if s.requests and sum(n for k, n in s.statuses.items() if k.startswith("4") and k != "429") > s.requests / 2]
    if wrong:
        notes.append(f"Most answers to {', '.join(wrong[:5])} were 4xx. Check the path, the sign-in and the body.")
    if not task.thresholds:
        notes.append("No thresholds are set, so these are measurements and nothing was judged.")
    return {
        "profile": task.profile, "users": task.users, "seconds": round(result.total.seconds, 1),
        "limits": limits.model_dump(), "total": result.total.summary(),
        "stages": {k: s.summary() for k, s in result.stages.items()},
        "requests": {k: s.summary() for k, s in result.requests.items()},
        "generator_limited": result.generator_limited, "thresholds": [asdict(j) for j in judged],
        "judged_on": JUDGED.get(task.profile, "whole test"), "notes": notes, "measured_at": int(time.time())}


def _observation(task, j: Judgement, report: str) -> Observation:
    want, got, short = _TEXT[j.metric]
    expected, actual = want.format(limit=j.limit), got.format(actual=j.actual)
    where = f" in the stage '{JUDGED[task.profile]}'" if task.profile in JUDGED else ""
    return Observation(
        key=f"load:{task.profile}:{j.metric}", kind="load_threshold", title=f"Load test ({task.profile}) is {short}",
        detail=f"Your threshold: {expected}. Measured{where}: {actual}, with up to {task.users} users for "
        f"{task.seconds} seconds.", page_url=task.base_url, severity=Severity.MEDIUM,
        evidence_level=EvidenceLevel.DETERMINISTIC, evidence_ids=[report],
        reproduction=[f"Run the load test '{task.profile}' with {task.users} users for {task.seconds} seconds"],
        data={"check": "load", "metric": j.metric, "expected": expected, "actual": actual})
