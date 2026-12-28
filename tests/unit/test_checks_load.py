"""The load generator against a small local server, through the real proxy."""

import http.server
import threading
import time
from types import SimpleNamespace

import pytest
from omniqa_contracts.protocol import JobPolicy, LoadInput, NetworkPolicy
from omniqa_worker.errors import EnvironmentFailure, JobCancelled, PolicyBlocked
from omniqa_worker.load import handler, profiles
from omniqa_worker.load.generator import Pacer
from omniqa_worker.load.stats import Histogram, Series, judge
from omniqa_worker.proxy import FilteringProxy
from omniqa_worker.redact import Redactor


class Site(http.server.BaseHTTPRequestHandler):
    hits: list[tuple[str, str]] = []
    delay = 0.0

    def do_GET(self):
        Site.hits.append((self.command, self.headers.get("Cookie", "")))
        time.sleep(self.delay)
        self.send_response(500 if self.path == "/broken" else 200)
        self.send_header("Set-Cookie", "session=of-one-visitor")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_DELETE = do_GET

    def log_message(self, *_a):
        pass


@pytest.fixture
def lab():
    Site.hits, Site.delay = [], 0.0
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host = f"127.0.0.1:{server.server_address[1]}"
    proxies = []

    def make(check=lambda: None, load=None, hosts=None, max_requests=1000, base=None, private=True, **task):
        network = NetworkPolicy(allowed_hosts=hosts or [host], allow_private=private, max_requests=max_requests,
                                requests_per_second=500)
        proxy = FilteringProxy(network).__enter__()
        proxies.append(proxy)
        used, uploads = {}, []
        limits = {"max_users": 5, "max_requests_per_second": 40, "max_seconds": 10} if load is None else load
        return SimpleNamespace(
            input=LoadInput(base_url=base or f"http://{host}", **{"requests": [{"path": "/"}], "seconds": 5, **task}),
            policy=JobPolicy(network=network, load=limits or None), proxy=proxy, proxy_url=proxy.url, redactor=Redactor(),
            account=lambda role: None, accounts=[], check_cancelled=check, paused=False, event=lambda *a, **k: None,
            meter=lambda k, n: used.update({k: used.get(k, 0) + n}), used=used, uploads=uploads,
            upload_json=lambda kind, value, label: uploads.append(value) or "ev1")

    yield make
    for p in proxies:
        p.__exit__()
    server.shutdown()


def test_measures_within_the_limits_and_judges_nothing_without_thresholds(lab):
    ctx = lab(users=3, profile="load")
    out = handler.run(ctx)
    m = out["metrics"]["load"]
    assert out["observations"] == [] and out["problems"] == {}
    assert 20 < m["total"]["requests"] <= 40 * 5 + 5 and m["total"]["error_rate"] == 0
    assert m["total"]["p50_ms"] <= m["total"]["p95_ms"] <= m["total"]["p99_ms"]
    assert ctx.used["load_requests"] == len(Site.hits) == m["total"]["requests"]
    assert {c for _, c in Site.hits} == {""}, "a cookie of one user reached another"
    assert ctx.uploads[0]["timeline"]


def test_a_missed_threshold_is_a_defect(lab):
    out = handler.run(lab(requests=[{"path": "/broken"}], users=2, thresholds={"error_rate": 0.01, "p95_ms": 60000}))
    assert [o["data"]["metric"] for o in out["observations"]] == ["error_rate"]
    assert out["observations"][0]["kind"] == "load_threshold"


def test_cancelling_stops_within_a_second_even_with_slow_answers(lab):
    Site.delay = 5
    began = time.monotonic()

    def check():
        if time.monotonic() - began > 1:
            raise JobCancelled("The run was cancelled")

    ctx = lab(check=check, users=5, profile="load")
    with pytest.raises(JobCancelled):
        handler.run(ctx)
    assert time.monotonic() - began < 2
    assert ctx.used["load_requests"] == len(Site.hits) >= 1


@pytest.mark.parametrize("change", [
    {"load": {}}, {"users": 6}, {"seconds": 11}, {"requests": [{"path": "http://other.test/"}]},
    {"requests": [{"path": "/", "method": "DELETE"}]}, {"private": False}])
def test_the_worker_refuses_what_is_not_approved(lab, change):
    with pytest.raises(PolicyBlocked):
        handler.run(lab(**change))
    assert Site.hits == []


def test_the_request_budget_and_a_dead_server_end_the_test(lab):
    out = handler.run(lab(max_requests=15))
    assert len(Site.hits) == 15 and "budget of 15" in out["problems"]["load"]
    with pytest.raises(EnvironmentFailure):
        handler.run(lab(base="http://127.0.0.1:9", hosts=["127.0.0.1:9"], users=3))


@pytest.mark.parametrize("profile", profiles.PROFILES)
def test_profiles_stay_within_the_peak(profile):
    seen = [profiles.at(profile, 40, 100, t / 10)[1] for t in range(0, 1100)]
    assert min(seen) >= 1 and max(seen) <= 40 and sum(s.share for s in profiles.PROFILES[profile]) == pytest.approx(1)
    if profile not in ("smoke", "baseline"):
        assert max(seen) == 40


def test_the_pacer_never_bursts():
    now = [0.0]
    p = Pacer(10, clock=lambda: now[0])
    assert [round(p.delay(), 2) for _ in range(3)] == [0, 0.1, 0.2]
    now[0] = 60
    assert [round(p.delay(), 2) for _ in range(2)] == [0, 0.1]


def test_percentiles_are_within_one_percent():
    h = Histogram()
    for ms in range(1, 1001):
        h.add(ms)
    assert h.percentile(50) == pytest.approx(500, rel=0.011) and h.percentile(95) == pytest.approx(950, rel=0.011)
    assert h.percentile(100) == 1000 and Histogram().percentile(95) is None


def test_thresholds_are_only_judged_when_they_can_be():
    s = Series(seconds=1)
    for _ in range(5):
        s.add(200, 900, None)
    assert judge({"p95_ms": 100}, s, generator_limited=False)[0].passed is None
    for _ in range(20):
        s.add(503, 900, None)
    assert [j.passed for j in judge({"p95_ms": 100, "error_rate": 0.5}, s, generator_limited=False)] == [False, False]
    assert judge({"min_rps": 100}, s, generator_limited=True)[0].passed is None
