"""The load generator: a number of users that each send the next request when the last one is answered, below a common
limit of requests per second. All traffic goes through the job's filtering proxy, which enforces the allowed hosts."""

import asyncio
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.cookiejar import DefaultCookiePolicy
from typing import Any

import httpx
from omniqa_contracts.protocol import LoadLimits, LoadRequest

from ..common import absolute
from ..errors import EnvironmentFailure, PolicyBlocked
from ..proxy import HEADER
from . import profiles
from .stats import Series

TICK = 0.2  # how often cancellation and the number of users are looked at
REQUEST_TIMEOUT = 30
DRAIN = 10  # seconds that open requests get after the test has ended
MAX_BODY = 5_000_000
POINTS = 300  # of the timeline


class Pacer:
    """Hands out evenly spaced send times. Time that nobody used is not saved up, so there are no bursts."""

    def __init__(self, per_second: float, clock: Callable[[], float] = time.monotonic):
        self.gap, self.clock, self.next = 1 / per_second, clock, 0.0
        self.waits = 0

    def delay(self) -> float:
        now = self.clock()
        at = max(now, self.next)
        self.next = at + self.gap
        if at > now:
            self.waits += 1
        return at - now


@dataclass
class Result:
    total: Series = field(default_factory=Series)
    stages: dict[str, Series] = field(default_factory=dict)
    requests: dict[str, Series] = field(default_factory=dict)
    timeline: list[Series] = field(default_factory=list)
    step: float = 1.0
    sent: int = 0
    paced: int = 0  # requests that had to wait for the limit
    lag: float = 0.0  # worst delay of this process itself, in seconds
    stopped: str = ""

    @property
    def generator_limited(self) -> bool:
        return self.paced * 2 > self.sent or self.lag > 0.5


class Generator:
    def __init__(self, *, proxy: Any, base_url: str, profile: str, requests: list[LoadRequest], users: int, seconds: int,
                 limits: LoadLimits, max_requests: int, headers: dict[str, str],
                 fill: Callable[[Any], Any], check: Callable[[], None], paused: Callable[[], bool], verify: bool = True):
        if users > limits.max_users or seconds > limits.max_seconds:
            raise PolicyBlocked(f"The test asks for {users} users and {seconds} seconds. The approval allows "
                                f"{limits.max_users} users and {limits.max_seconds} seconds")
        for r in requests:
            if not proxy.url_allowed(absolute(base_url, r.path)):
                raise PolicyBlocked("A request is outside the environment's allowed hosts")
        self.proxy, self.base_url, self.profile, self.plan = proxy, base_url, profile, requests
        self.users, self.seconds, self.max_requests = users, seconds, max_requests
        self.headers, self.fill, self.verify = headers, fill, verify
        self.check, self.paused = check, paused
        self.pacer = Pacer(limits.max_requests_per_second)
        self.result = Result(step=max(1.0, seconds / POINTS))
        self.began = 0.0
        self.active = 1
        self.stage = ""
        self.over = False
        self.open: dict[int, tuple[LoadRequest, Series, float]] = {}  # by user

    def run(self) -> Result:
        asyncio.run(self._run())
        return self.result

    async def _run(self) -> None:
        self.go = asyncio.Event()
        self.go.set()
        limits = httpx.Limits(max_connections=self.users, max_keepalive_connections=self.users)
        # `check` raises on cancellation and at the deadline. It blocks during a pause, so it always runs in a thread.
        async with httpx.AsyncClient(proxy=self.proxy.url, trust_env=False, timeout=REQUEST_TIMEOUT, verify=self.verify,
                                     limits=limits, headers={"User-Agent": "OmniQA-load/1.0", **self.headers}) as client:
            # One client serves all users, so it must not carry a cookie from one user's answer to another's request.
            client.cookies.jar.set_policy(DefaultCookiePolicy(allowed_domains=[]))
            self.began = time.monotonic()
            self._set_stage(0)
            tasks = [asyncio.create_task(self._user(i, client)) for i in range(self.users)]
            try:
                await self._supervise()
                await self._drain(tasks)
            finally:
                # On cancellation this drops open requests at once instead of waiting for slow answers.
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    def _set_stage(self, elapsed: float) -> None:
        self.stage, self.active = profiles.at(self.profile, self.users, self.seconds, elapsed)

    async def _supervise(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(TICK)
            if self.paused():
                last = await self._wait_out_pause()
            await asyncio.to_thread(self.check)
            now = time.monotonic()
            self.result.lag = max(self.result.lag, now - last - TICK)
            self._count_time(now - last)
            last = now
            if self.proxy.blocked:
                host, reason = next(iter(self.proxy.blocked.items()))
                raise PolicyBlocked(f"{host}: {reason}")
            if self.result.total.requests >= 20 and self.result.total.statuses["unreachable"] == self.result.total.requests:
                raise EnvironmentFailure("The application is not reachable")
            elapsed = now - self.began
            if elapsed >= self.seconds:
                return
            if self.result.sent >= self.max_requests:
                self.result.stopped = f"The budget of {self.max_requests} requests was used up before the end."
                return
            self._set_stage(elapsed)

    def _count_time(self, seconds: float) -> None:
        self.result.total.seconds += seconds
        self._stage().seconds += seconds

    def _stage(self) -> Series:
        return self.result.stages.setdefault(self.stage, Series())

    async def _wait_out_pause(self) -> float:
        """Open requests may finish. The pause itself does not count as test time."""
        self.go.clear()
        started = time.monotonic()
        await asyncio.to_thread(self.check)
        now = time.monotonic()
        self.began += now - started
        self.go.set()
        return now

    async def _drain(self, tasks: list[asyncio.Task]) -> None:
        self.over = True
        end = time.monotonic() + DRAIN
        while self.open and time.monotonic() < end:
            await asyncio.sleep(TICK / 2)
            await asyncio.to_thread(self.check)
        for r, stage, started in list(self.open.values()):  # leaving these out would hide the slowest answers
            self._record(r, stage, started, None, "unfinished")
        self.open.clear()

    async def _user(self, number: int, client: httpx.AsyncClient) -> None:
        weights = [r.weight for r in self.plan]
        while not self.over:
            await self.go.wait()
            if number >= self.active:
                await asyncio.sleep(TICK / 2)
                continue
            wait = self.pacer.delay()
            if wait > 0.0005:
                self.result.paced += 1
                await asyncio.sleep(wait)
                await self.go.wait()
            if self.over or self.result.sent >= self.max_requests:
                return
            self.result.sent += 1
            r = random.choices(self.plan, weights)[0]
            stage = self._stage()
            self.open[number] = (r, stage, time.monotonic())
            status, failure = await self._send(client, r)
            if number in self.open:
                self._record(*self.open.pop(number), status, failure)
            if failure:
                await asyncio.sleep(0.1)  # a dead server must not turn this into a tight loop

    async def _send(self, client: httpx.AsyncClient, r: LoadRequest) -> tuple[int | None, str | None]:
        """(status, failure). Redirects are not followed, so each answer is measured on its own."""
        kw: dict[str, Any] = {} if r.json_body is None else {"json": self.fill(r.json_body)}
        try:
            async with client.stream(r.method, absolute(self.base_url, self.fill(r.path)), **kw) as response:
                size = 0
                async for chunk in response.aiter_raw():
                    size += len(chunk)
                    if size > MAX_BODY:
                        break
                marker = response.headers.get(HEADER) if self.base_url.startswith("http://") else None
                # "blocked" also shows in proxy.blocked, where the supervisor sees it and stops the test.
                return (None, marker) if marker else (response.status_code, None)
        except httpx.TimeoutException:
            return None, "timeout"
        except httpx.HTTPError as e:
            return None, "unreachable" if isinstance(e, httpx.ConnectError | httpx.ProxyError) else "connection_lost"

    def _record(self, r: LoadRequest, stage: Series, started: float, status: int | None, failure: str | None) -> None:
        ms = (time.monotonic() - started) * 1000
        line = self.result.timeline
        point = min(max(int((started - self.began) / self.result.step), 0), POINTS + 1)
        while len(line) <= point:
            line.append(Series(seconds=self.result.step))
        by_request = self.result.requests.setdefault(f"{r.method} {r.path}", Series(seconds=self.seconds))
        for series in (self.result.total, stage, by_request, line[point]):
            series.add(status, ms, failure)
