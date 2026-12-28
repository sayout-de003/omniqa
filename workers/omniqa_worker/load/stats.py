"""Constant-memory statistics. A long test can send millions of requests."""

import math
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

GROWTH = math.log(1.01)  # buckets 1% apart, so a percentile is at most 1% off


class Histogram:
    def __init__(self) -> None:
        self.buckets: Counter[int] = Counter()
        self.count, self.total, self.low, self.high = 0, 0.0, math.inf, 0.0

    def add(self, ms: float) -> None:
        self.buckets[math.ceil(math.log(max(ms, 0.01)) / GROWTH)] += 1
        self.count += 1
        self.total += ms
        self.low, self.high = min(self.low, ms), max(self.high, ms)

    def percentile(self, p: float) -> float | None:
        if not self.count:
            return None
        rank, seen = math.ceil(self.count * p / 100), 0
        for bucket in sorted(self.buckets):
            seen += self.buckets[bucket]
            if seen >= rank:
                return round(min(self.high, max(self.low, math.exp(bucket * GROWTH))), 1)
        return round(self.high, 1)

    def summary(self) -> dict[str, float | None]:
        return {"p50_ms": self.percentile(50), "p95_ms": self.percentile(95), "p99_ms": self.percentile(99),
                "average_ms": round(self.total / self.count, 1) if self.count else None,
                "max_ms": round(self.high, 1) if self.count else None}


@dataclass
class Series:
    """Results of one stage, one request or the whole test. The latency covers answered requests only."""

    latency: Histogram = field(default_factory=Histogram)
    requests: int = 0
    errors: int = 0
    statuses: Counter = field(default_factory=Counter)
    seconds: float = 0.0

    def add(self, status: int | None, ms: float, failure: str | None) -> None:
        self.requests += 1
        self.statuses[failure or str(status)] += 1
        if status is not None:
            self.latency.add(ms)
        # 4xx other than 429 usually means a wrong request, not a failing server. `statuses` shows them.
        if status is None or status >= 500 or status == 429:
            self.errors += 1

    @property
    def error_rate(self) -> float:
        return self.errors / self.requests if self.requests else 0.0

    def summary(self) -> dict[str, Any]:
        return {"requests": self.requests, "errors": self.errors, "error_rate": round(self.error_rate, 4),
                "requests_per_second": round(self.requests / self.seconds, 2) if self.seconds else None,
                **self.latency.summary(), "statuses": dict(self.statuses.most_common(20))}


MIN_SAMPLE = 20


@dataclass
class Judgement:
    metric: str
    limit: float
    actual: float | None
    passed: bool | None  # None = could not be judged
    note: str = ""


def judge(thresholds: dict[str, float], s: Series, *, generator_limited: bool) -> list[Judgement]:
    """Only the customer's own thresholds are judged."""
    out = []
    few = s.requests < MIN_SAMPLE
    for metric, limit in thresholds.items():
        if metric == "p95_ms":
            actual = s.latency.percentile(95)
            ok = None if few or actual is None else actual <= limit
        elif metric == "error_rate":
            actual = round(s.error_rate, 4)
            ok = None if few else s.error_rate <= limit
        elif metric == "min_rps":
            actual = round(s.requests / s.seconds, 2) if s.seconds else None
            ok = None if actual is None else actual >= limit
            if ok is False and generator_limited:
                out.append(Judgement(metric, limit, actual, None, "The load generator or its limit was the bottleneck."))
                continue
        else:
            out.append(Judgement(metric, limit, None, None, "This threshold is not known."))
            continue
        out.append(Judgement(metric, limit, actual, ok, "" if ok is not None else
                             f"Fewer than {MIN_SAMPLE} requests are too few to judge."))
    return out
