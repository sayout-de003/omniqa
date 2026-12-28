"""The numbers of the deployment check must be right, and measured."""

import importlib.util
from pathlib import Path

import pytest
from omniqa.core.metrics import DISPATCH

SPEC = importlib.util.spec_from_file_location("smoke", Path(__file__).parents[2] / "infrastructure/ci/smoke.py")
smoke = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(smoke)


@pytest.mark.parametrize(("p", "expected"), [(50, 50), (95, 95), (99, 99)])
def test_percentiles_are_nearest_rank(p, expected):
    assert smoke.percentile([float(x) for x in range(100, 0, -1)], p) == expected
    assert smoke.percentile([7.0], p) == 7.0


def test_the_histogram_is_read_as_prometheus_writes_it():
    from prometheus_client import generate_latest

    before = smoke.histogram(generate_latest().decode(), "omniqa_job_dispatch_seconds")
    DISPATCH.labels("connection.check", "cloud").observe(.1)
    DISPATCH.labels("browser.audit", "agent").observe(7)
    after = smoke.histogram(generate_latest().decode(), "omniqa_job_dispatch_seconds")
    new = {k: n - before.get(k, 0) for k, n in after.items()}
    assert smoke.DISPATCH_TARGET_S in new
    assert (new[5.0], new[10.0], new[float("inf")]) == (1, 2, 2)
