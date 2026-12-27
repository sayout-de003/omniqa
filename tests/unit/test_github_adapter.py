import hashlib
import hmac
import json

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from omniqa.adapters import github
from omniqa.core.config import get_settings
from omniqa.core.errors import Conflict, Forbidden, Invalid, NotFound, RateLimited, Unavailable
from pydantic import SecretStr

API = "https://api.github.com"
R = f"{API}/repos/acme/shop"
BASE, TREE, OTHER, COMMIT = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)


@pytest.fixture
def key(monkeypatch):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
    monkeypatch.setattr(get_settings(), "github_app_id", "42")
    monkeypatch.setattr(get_settings(), "github_app_private_key", SecretStr(pem))
    return private.public_key()


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(github.time, "sleep", lambda _s: None)


@respx.mock
def test_installation_token_is_narrowed_and_signed(key):
    route = respx.post(f"{API}/app/installations/7/access_tokens").respond(201, json={"token": "ghs_x"})
    assert github.GitHubApp().installation_token("7", ["shop"], {"contents": "read"}) == "ghs_x"
    request = route.calls.last.request
    assert json.loads(request.content) == {"repositories": ["shop"], "permissions": {"contents": "read"}}
    claims = jwt.decode(request.headers["authorization"].split()[1], key, algorithms=["RS256"])
    assert claims["iss"] == "42" and claims["exp"] - claims["iat"] <= 600


def test_app_must_be_configured():
    with pytest.raises(Unavailable):
        github.GitHubApp()


@respx.mock
def test_repository_pages_never_follow_another_host():
    respx.get(f"{API}/installation/repositories", params={"per_page": "100"}).respond(
        json={"repositories": [{"full_name": "acme/a"}]}, headers={"link": '<https://evil.example/p2>; rel="next"'})
    evil = respx.get("https://evil.example/p2").respond(json={"repositories": []})
    assert [r["full_name"] for r in github.list_repositories("t")] == ["acme/a"]
    assert not evil.called


def branch_mocks(existing=404):
    respx.get(f"{R}/git/commits/{BASE}").respond(json={"tree": {"sha": TREE}, "parents": []})
    respx.get(f"{R}/git/trees/{TREE}").respond(json={"truncated": False, "tree": [
        {"path": "run.sh", "mode": "100755", "sha": "1"}, {"path": "old.py", "mode": "100644", "sha": "2"},
        {"path": "link", "mode": "120000", "sha": "3"}]})
    respx.post(f"{R}/git/blobs").respond(201, json={"sha": "e" * 40})
    respx.get(f"{R}/git/ref/heads/omniqa/fix-1").respond(existing, json={"object": {"sha": COMMIT}})
    return respx.post(f"{R}/git/trees").respond(201, json={"sha": OTHER})


@respx.mock
def test_branch_keeps_modes_and_deletes():
    tree = branch_mocks()
    respx.post(f"{R}/git/commits").respond(201, json={"sha": COMMIT})
    ref = respx.post(f"{R}/git/refs").respond(201, json={})
    sha = github.create_branch_with_patch("t", "acme/shop", BASE, "omniqa/fix-1",
                                          {"run.sh": "x", "old.py": None, "new.py": "y"}, "Fix")
    assert sha == COMMIT
    entries = {e["path"]: (e["mode"], e["sha"]) for e in json.loads(tree.calls.last.request.content)["tree"]}
    assert entries == {"run.sh": ("100755", "e" * 40), "old.py": ("100644", None), "new.py": ("100644", "e" * 40)}
    assert json.loads(ref.calls.last.request.content) == {"ref": "refs/heads/omniqa/fix-1", "sha": COMMIT}


@respx.mock
@pytest.mark.parametrize(("tree", "ok"), [(OTHER, True), ("f" * 40, False)])
def test_repeating_a_branch_is_safe_but_never_overwrites(tree, ok):
    branch_mocks(existing=200)
    respx.get(f"{R}/git/commits/{COMMIT}").respond(json={"tree": {"sha": tree}, "parents": [{"sha": BASE}]})
    args = ("t", "acme/shop", BASE, "omniqa/fix-1", {"run.sh": "x"}, "Fix")
    if ok:
        assert github.create_branch_with_patch(*args) == COMMIT
    else:
        with pytest.raises(Conflict):
            github.create_branch_with_patch(*args)


@respx.mock
@pytest.mark.parametrize(("branch", "files"), [
    ("main", {"a": "b"}), ("omniqa/../main", {"a": "b"}), ("omniqa/fix-1", {}), ("omniqa/fix-1", {"../a": "b"}),
    ("omniqa/fix-1", {".git/config": "b"}), ("omniqa/fix-1", {"link": "b"})])
def test_unsafe_branches_and_paths_are_refused(branch, files):
    branch_mocks()
    with pytest.raises(Invalid):
        github.create_branch_with_patch("t", "acme/shop", BASE, branch, files, "Fix")


@respx.mock
def test_pull_request_is_reused():
    pr = {"number": 5, "html_url": "https://github.com/acme/shop/pull/5", "state": "open"}
    respx.get(f"{R}/pulls").respond(json=[pr])
    create = respx.post(f"{R}/pulls").respond(201, json=pr)
    out = github.open_pull_request("t", "acme/shop", "omniqa/fix-1", "main", "Fix", "Body")
    assert out["number"] == 5 and not out["created"] and not create.called
    with pytest.raises(Invalid):
        github.open_pull_request("t", "acme/shop", "feature", "main", "Fix", "Body")


@respx.mock
def test_check_run_in_progress_is_completed_in_place(monkeypatch):
    monkeypatch.setattr(get_settings(), "github_app_id", "42")
    respx.get(f"{R}/commits/{BASE}/check-runs").respond(json={"check_runs": [
        {"id": 1, "status": "in_progress", "app": {"id": 99}}, {"id": 2, "status": "in_progress", "app": {"id": 42}}]})
    patch = respx.patch(f"{R}/check-runs/2").respond(json={"id": 2})
    assert github.create_check_run("t", "acme/shop", head_sha=BASE, name="OmniQA", conclusion="failure", title="Gate",
                                   summary="2 failed") == 2
    body = json.loads(patch.calls.last.request.content)
    assert (body["status"], body["conclusion"]) == ("completed", "failure") and "head_sha" not in body


@respx.mock
def test_comment_is_updated_only_when_a_bot_wrote_it():
    respx.get(f"{R}/issues/5/comments").respond(json=[
        {"id": 1, "body": "<!-- m --> pasted", "user": {"type": "User"}}, {"id": 2, "body": "<!-- m -->\nold", "user": {"type": "Bot"}}])
    respx.patch(f"{R}/issues/comments/2").respond(json={"id": 2})
    assert github.upsert_pr_comment("t", "acme/shop", 5, marker="<!-- m -->", body="new") == 2


@respx.mock
@pytest.mark.parametrize(("status", "headers", "error"), [
    (403, {"x-ratelimit-remaining": "0"}, RateLimited), (403, {}, Forbidden), (404, {}, NotFound), (502, {}, Unavailable)])
def test_errors_are_translated(status, headers, error):
    route = respx.get(f"{R}/git/ref/heads/main").respond(status, headers=headers, json={"message": "no"})
    with pytest.raises(error):
        github.branch_sha("t", "acme/shop", "main")
    assert route.call_count == (3 if status == 502 else 1)


@respx.mock
def test_writes_are_not_repeated():
    route = respx.post(f"{R}/issues/5/comments").mock(side_effect=httpx.ReadTimeout("slow"))
    respx.get(f"{R}/issues/5/comments").respond(json=[])
    with pytest.raises(Unavailable):
        github.upsert_pr_comment("t", "acme/shop", 5, marker="<!-- m -->", body="x")
    assert route.call_count == 1


@pytest.mark.parametrize("name", ["acme", "acme/../x", "acme/shop/x", "acme/..", "-a/b", "acme/sh op"])
def test_repository_names_cannot_change_the_url(name):
    with pytest.raises(Invalid):
        github.branch_sha("t", name, "main")


def test_webhook_signature():
    good = "sha256=" + hmac.new(b"s", b"{}", hashlib.sha256).hexdigest()
    assert github.verify_webhook("s", b"{}", good)
    for secret, body, signature in (("s", b"{ }", good), ("x", b"{}", good), ("", b"{}", good), ("s", b"{}", ""), ("s", b"{}", "sha256=é")):
        assert not github.verify_webhook(secret, body, signature)
