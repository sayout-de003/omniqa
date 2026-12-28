"""Signatures of incoming webhooks, and the one form their contents are read into."""

import base64
import hashlib
import hmac
import json
import time

import pytest
from omniqa.adapters import gitlab as gitlab_adapter
from omniqa.db.models import Environment, Project
from omniqa.modules.ci import events
from omniqa.modules.ci.service import deployment_environment, wanted_trigger
from omniqa.modules.hooks.service import verify

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
A, B = "a" * 40, "b" * 40


def test_the_example_of_the_bitbucket_documentation():
    good = "sha256=a4771c39fbe90f317c7824e83ddef3caae9cb3d976c214ace1f2937e133263c9"
    for kind in ("bitbucket", "jira"):
        assert verify(kind, "It's a Secret to Everybody", b"Hello World!", {"x-hub-signature": good})
        assert not verify(kind, "It's a Secret to Everybody", b"Hello World?", {"x-hub-signature": good})
        assert not verify(kind, "It's a Secret to Everybody", b"Hello World!", {})


def test_gitlab_signature_wins_over_the_token():
    now, body = 1_800_000_000, b'{"a":1}'
    mac = base64.b64encode(hmac.new(b"k" * 32, f"id1.{now}.".encode() + body, hashlib.sha256).digest()).decode()
    signed = {"webhook-id": "id1", "webhook-timestamp": str(now), "webhook-signature": f"v1,{mac}"}
    assert verify("gitlab", SECRET, body, signed, now)
    assert not verify("gitlab", SECRET, body, signed, now + 3600)
    assert not verify("gitlab", SECRET, body + b" ", signed, now)
    token = {"x-gitlab-token": gitlab_adapter.plain_token(SECRET)}
    assert verify("gitlab", SECRET, body, token, now)
    assert not verify("gitlab", SECRET, body, token | signed | {"webhook-signature": "v1,AAAA"}, now)
    assert not verify("gitlab", SECRET, body, {"x-gitlab-token": "é"}, now) and not verify("gitlab", SECRET, body, {}, now)


def test_linear_checks_signature_and_age():
    now = time.time()
    for age, ok in ((0, True), (3600, False)):
        body = json.dumps({"webhookTimestamp": int((now - age) * 1000)}).encode()
        headers = {"linear-signature": hmac.new(b"s", body, hashlib.sha256).hexdigest()}
        assert verify("linear", "s", body, headers, now) is ok
        assert not verify("linear", "x", body, headers, now)


def test_an_unknown_kind_is_never_accepted():
    assert not verify("other", "s", b"", {})


@pytest.mark.parametrize("header", ["", "t=", "t=abc,v1=x", "v1=x", "t=²,v1=x"])
def test_malformed_deployment_signatures(header):
    assert not verify("deploy", "s", b"{}", {"x-omniqa-signature": header})


def mr(action, **attributes):
    return {"object_kind": "merge_request", "project": {"path_with_namespace": "acme/shop"}, "object_attributes": {
        "iid": 3, "action": action, "last_commit": {"id": A}, "source_branch": "fix", "source_project_id": 1, "target_project_id": 1} | attributes}


def test_gitlab_events():
    [e] = events.gitlab(mr("open"))
    assert (e.kind, e.pull, e.sha, e.branch, e.fork) == ("pull_request", 3, A, "fix", False)
    assert events.gitlab(mr("update")) == []  # a new label
    assert events.gitlab(mr("update", oldrev=B))[0].kind == "pull_request"
    assert events.gitlab(mr("open", source_project_id=2))[0].fork
    assert [e.merged for e in (events.gitlab(mr("merge")) + events.gitlab(mr("close")))] == [True, False]
    assert {e.kind for e in events.gitlab(mr("reopen"))} == {"pull_request", "reopened"}
    push = {"object_kind": "push", "ref": "refs/heads/main", "before": B, "after": A, "project": {"path_with_namespace": "acme/shop"}}
    assert (events.gitlab(push)[0].sha, events.gitlab(push)[0].base) == (A, B)
    assert events.gitlab(push | {"before": "0" * 40})[0].base == ""
    assert events.gitlab(push | {"after": "0" * 40}) == []
    done = {"object_kind": "deployment", "status": "success", "deployment_id": 15, "environment": "staging", "ref": "main",
            "environment_external_url": "https://staging.example.com", "project": {"path_with_namespace": "acme/shop"},
            "commit_url": f"https://gitlab.com/acme/shop/-/commit/{A}"}
    [e] = events.gitlab(done)
    assert (e.kind, e.sha, e.environment, e.delivery) == ("deployment", A, "staging", "15")
    assert events.gitlab(done | {"status": "running"}) == []


def test_bitbucket_events():
    repo = {"repository": {"full_name": "acme/shop"}}
    pr = {"id": 5, "source": {"commit": {"hash": A[:12]}, "branch": {"name": "fix"}, "repository": {"full_name": "Acme/shop"}}}
    [e] = events.bitbucket("pullrequest:created", repo | {"pullrequest": pr})
    assert (e.kind, e.pull, e.fork) == ("pull_request", 5, False)
    gone = pr | {"source": pr["source"] | {"repository": None}}  # the fork was deleted
    assert events.bitbucket("pullrequest:updated", repo | {"pullrequest": gone})[0].fork
    assert events.bitbucket("pullrequest:fulfilled", repo | {"pullrequest": pr})[0].merged
    assert not events.bitbucket("pullrequest:rejected", repo | {"pullrequest": pr})[0].merged
    change = {"new": {"type": "branch", "name": "main", "target": {"hash": A}}, "old": None}
    push = repo | {"push": {"changes": [change, {"new": None, "old": change["new"]}, {"new": change["new"] | {"type": "tag"}, "old": None}]}}
    assert [(e.sha, e.branch, e.base) for e in events.bitbucket("repo:push", push)] == [(A, "main", "")]


def test_github_deployments():
    p = {"repository": {"full_name": "acme/shop"}, "deployment": {"id": 1, "sha": A, "ref": "main", "environment": "Staging"},
         "deployment_status": {"id": 77, "state": "success", "environment_url": "https://x.example.com"}}
    [e] = events.github("deployment_status", p)
    assert (e.kind, e.environment, e.delivery) == ("deployment", "Staging", "77")
    assert events.github("deployment_status", p | {"deployment_status": {"id": 78, "state": "failure"}}) == []


def test_a_deployment_is_matched_by_name_then_by_host_and_never_guessed():
    envs = [Environment(name="Staging", base_url="https://staging.example.com"), Environment(name="Live", base_url="https://www.example.com/")]
    event = lambda **kw: events.Event("deployment", "acme/shop", **kw)  # noqa: E731
    assert deployment_environment(envs, event(environment="staging")) is envs[0]
    assert deployment_environment(envs, event(environment="production", environment_url="https://www.example.com/x")) is envs[1]
    assert deployment_environment(envs, event(environment="preview")) is None
    assert deployment_environment([Environment(name="", base_url="https://a.example.com")], event()) is None


def test_fork_runs_can_be_turned_off_on_their_own():
    fork = events.Event("pull_request", "acme/shop", fork=True)
    own = events.Event("pull_request", "acme/shop")
    p = Project(quality_gate={"triggers": {"fork_pull_request": False}})
    assert wanted_trigger(p, own) and not wanted_trigger(p, fork)
    off = Project(quality_gate={"triggers": {"pull_request": False}})
    assert not wanted_trigger(off, fork) and wanted_trigger(Project(quality_gate={}), fork)
