"""Sends several requests at the same moment, within the budget and the rate limit of the job."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.scenario import HttpRequest

from .common import absolute, route_of
from .errors import EnvironmentFailure, PolicyBlocked, WorkerError
from .http_client import Auth, HttpClient, HttpResult, request_options

MAX_TOGETHER = 20
START_SECONDS = 20  # until every connection must stand


def reserve(http: HttpClient, count: int) -> None:
    """Waits until the rate limit lets all of them through without a pause between them."""
    proxy, network = http.ctx.proxy, http.ctx.policy.network
    if proxy.count + count > network.max_requests:
        raise PolicyBlocked("The request budget of this job is used up")
    while (wait := proxy.seconds_until(count)) != 0:
        if wait is None:
            raise PolicyBlocked(f"{count} requests at the same moment are more than this environment allows in a second "
                                f"({network.requests_per_second:g})")
        http.ctx.check_cancelled()
        time.sleep(min(wait, 0.5))


def send_together(http: HttpClient, items: list[tuple[HttpRequest, Auth]]) -> list[HttpResult]:
    """Every thread opens its connection first and waits just before it sends, so that slow handshakes do not spread the
    requests out. The answers come back in the order of the requests."""
    reserve(http, len(items))
    barrier = threading.Barrier(len(items))
    sent_at: dict[int, float] = {}

    def one(i: int) -> HttpResult:
        step, auth = items[i]

        def trace(event: str, info: dict) -> None:
            # CONNECT only opens the tunnel through the proxy.
            if event == "http11.send_request_headers.started" and info["request"].method != b"CONNECT" and i not in sent_at:
                barrier.wait(START_SECONDS)
                sent_at[i] = time.perf_counter()

        try:
            with http.client(auth.cookies) as c:
                result = http.fetch(c, step.method, step.url, extensions={"trace": trace}, **request_options(step, auth))
                fresh[i] = dict(c.cookies.items())
                return result
        except BaseException:
            barrier.abort()  # the others must not wait for a request that never starts
            raise

    fresh: dict[int, dict[str, str]] = {}
    with ThreadPoolExecutor(len(items)) as pool:
        futures = [pool.submit(one, i) for i in range(len(items))]
    errors = [e for f in futures if (e := f.exception()) is not None]
    if errors:
        # A broken barrier is only the consequence of another request's problem.
        raise next((e for e in errors if isinstance(e, WorkerError)), None) or next(
            (e for e in errors if not isinstance(e, threading.BrokenBarrierError)), None) or EnvironmentFailure(
            "The requests could not be started at the same moment")
    results = [f.result() for f in futures]
    for i, (_, auth) in enumerate(items):
        auth.cookies.update(fresh.get(i, {}))
    _record(http, items, results, sent_at)
    return results


def _record(http: HttpClient, items: list[tuple[HttpRequest, Auth]], results: list[HttpResult], sent_at: dict[int, float]) -> None:
    r, first = http.ctx.redactor, min(sent_at.values(), default=0)
    http.ctx.upload_json(EvidenceType.API_EXCHANGE, {
        "together": len(items), "session": http.session,
        "exchanges": [{
            "request": {"method": step.method, "url": absolute(http.base_url, step.url), "query": step.query,
                        "headers": r.headers(step.headers), "as_role": step.auth_role,
                        "body": step.json_body if step.json_body is not None else step.form_body or step.raw_body},
            "response": {"status": x.status, "headers": r.headers(x.headers), "body": x.body[:5000], "ms": round(x.ms, 1)},
            "sent_after_ms": round((sent_at[i] - first) * 1000, 2) if i in sent_at else None,
        } for i, ((step, _), x) in enumerate(zip(items, results, strict=True))],
    }, f"{len(items)} requests at once: {', '.join(dict.fromkeys(f'{s.method} {route_of(s.url)}' for s, _ in items))}"[:300],
        scenario_execution_id=getattr(http.ctx.input, "scenario_execution_id", None))
