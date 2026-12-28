import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from omniqa.core.errors import Invalid, Unauthenticated
from omniqa.modules.ci import events
from omniqa.modules.ci.service import _plain
from omniqa.modules.jobs import tokens
from omniqa.modules.jobs.service import effective_permissions
from omniqa.modules.reporting import service as reporting
from omniqa.modules.schedules.service import check_cron

IDS = {"org_id": "org_a", "project_id": "p", "run_id": "r", "job_id": "job_1", "lease_id": "l1"}


def test_execution_token_round_trip_and_rejection():
    token = tokens.issue(**IDS, timeout_seconds=60)
    claims = tokens.verify(token)
    assert (claims.org_id, claims.job_id, claims.lease_id) == ("org_a", "job_1", "l1")
    body = jwt.decode(token, options={"verify_signature": False})
    forged = jwt.encode(body | {"org": "org_b"}, "k" * 40, algorithm="HS256")
    expired = jwt.encode(body | {"exp": datetime.now(UTC) - timedelta(seconds=5)}, tokens._key(), algorithm="HS256")
    unsigned = jwt.encode(body, "", algorithm="none")
    for bad in (forged, expired, unsigned, "nonsense"):
        with pytest.raises(Unauthenticated):
            tokens.verify(bad)


@pytest.mark.parametrize(("env_flag", "production", "asked", "approved", "expected"), [
    (True, False, None, False, True),  # standing approval on the environment
    (True, False, False, False, False),  # the run opted out
    (True, True, None, False, False),  # never standing in production
    (False, False, True, False, False),  # asked for, not approved
    (False, False, True, True, True),
    (True, True, True, True, True),
])
def test_destructive_permission(env_flag, production, asked, approved, expected):
    env = SimpleNamespace(allow_destructive=env_flag, allow_security_active=False, is_production=production)
    run = SimpleNamespace(config={} if asked is None else {"allow_destructive": asked}, approved_by="u" if approved else None)
    assert effective_permissions(env, run) == (expected, False)


@pytest.mark.parametrize("cron", ["0 2 * * 1-5", "*/15 * * * *", "0,30 8-18 * * MON"])
def test_good_cron(cron):
    assert check_cron(cron) == cron


@pytest.mark.parametrize("cron", ["* * * * *", "*/5 * * * *", "0-59 * * * *", "0 2 * *", "@hourly", "99 * * * *", "0 2 * * *; rm"])
def test_bad_or_too_frequent_cron(cron):
    with pytest.raises(Invalid):
        check_cron(cron)


def report():
    e = {"id": "e", "category": "ui", "quarantined": False, "flaky": False, "failure_classification": None, "summary": "",
         "duration_seconds": 1.5, "scenario_id": "s", "priority": 1}
    cov = {"covered": 1, "total": 2, "percent": 50.0}
    return {
        "run": {"id": "r", "project": "<Shop>", "environment": "staging", "base_url": "https://x", "status": "partial",
                "commit_sha": None, "finished_at": None},
        "summary": {"executions": {"passed": 1, "failed": 1, "flaky": 1, "skipped": 0, "not_evaluated": 1}, "problems": ["p"],
                    "coverage": {"features": cov, "scenarios": cov, "execution": cov,
                                 "source": {"covered": 0, "total": 0, "percent": None, "note": "No repository is connected."}}},
        "gate": {"passed": False, "rules": [{"passed": False, "description": "d", "detail": "x"}]},
        "executions": [e | {"title": "ok", "status": "passed"}, e | {"title": "=cmd()", "status": "failed", "summary": "a\x00b"},
                       e | {"title": "wobbly", "status": "failed", "flaky": True}, e | {"title": "stuck", "status": "blocked"}],
        "findings": [{"id": "f1", "title": "<script>alert(1)</script>", "description": "", "classification": "confirmed_bug",
                      "severity": "high", "confidence": "high", "evidence_level": "deterministic", "status": "open",
                      "page_url": "/x", "expected": "a", "actual": "b", "reproduction": ["Open"], "reproduced_count": 2,
                      "attempted_count": 2, "source_refs": [{"path": "app.py", "line_start": 7}], "root_cause": {}}],
        "untested_features": [], "limits": "l",
    }


def test_junit_never_shows_flaky_or_blocked_as_passed():
    suite = ET.fromstring(reporting.to_junit(report()).split("\n", 1)[1])
    assert {k: suite.get(k) for k in ("tests", "failures", "errors", "skipped")} == {
        "tests": "4", "failures": "1", "errors": "1", "skipped": "1"}
    assert [len(c) for c in suite] == [0, 1, 1, 1]


def test_csv_html_and_sarif_are_safe():
    r = report()
    assert "'=cmd()" in reporting.to_csv(r)
    html = reporting.to_html(r)
    assert "<script>" not in html and "&lt;script&gt;" in html and "No repository is connected" in html
    sarif = reporting.to_sarif(r)["runs"][0]
    assert sarif["results"][0]["locations"][0]["physicalLocation"]["region"]["startLine"] == 7
    assert sarif["results"][0]["level"] == "error"


def test_counts_keep_flaky_and_unfinished_apart():
    def ex(status, flaky=False):
        return SimpleNamespace(status=status, flaky=flaky)

    n = reporting.count([ex("passed"), ex("failed"), ex("failed", True), ex("running"), ex("cancelled")])
    assert (n["passed"], n["failed"], n["flaky"], n["not_evaluated"], n["evaluated"]) == (1, 1, 1, 2, 3)


@pytest.mark.parametrize(("a", "b"), [("/items/{id}", "/items/:id"), ("/items/<int:id>/", "/items/{item_id}")])
def test_route_shapes_match_across_frameworks(a, b):
    assert reporting._shape(a) == reporting._shape(b)


def test_webhook_targets():
    repo = {"full_name": "a/b"}
    pr = {"head": {"sha": "s", "ref": "f", "repo": repo}}
    base = {"action": "opened", "number": 3, "repository": repo, "pull_request": pr}
    [e] = events.github("pull_request", base)
    assert (e.kind, e.pull, e.fork) == ("pull_request", 3, False)
    fork = base | {"pull_request": {"head": {"sha": "s", "ref": "f", "repo": {"full_name": "evil/b"}}}}
    assert events.github("pull_request", fork)[0].fork
    [closed] = events.github("pull_request", base | {"action": "closed", "pull_request": pr | {"merged": True}})
    assert closed.kind == "closed" and closed.merged
    push = {"ref": "refs/heads/main", "after": "s", "repository": repo, "commits": [{"added": ["x"], "modified": ["y"]}]}
    assert events.github("push", push)[0].files == ["x", "y"]
    assert events.github("push", push | {"ref": "refs/tags/v1"}) == []


def test_comment_text_cannot_mention_or_link():
    out = _plain("hi @team [x](http://e) <img>\n# big")
    assert "@team" not in out and "\n" not in out and "\\[x\\]" in out and "\\<img\\>" in out
