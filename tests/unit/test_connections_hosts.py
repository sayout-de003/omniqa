"""GitLab, Bitbucket and the client they share, against recorded shapes of their APIs."""

import base64
import json

import pytest
import respx
from omniqa.adapters import gitlab
from omniqa.adapters.bitbucket import API as BB
from omniqa.adapters.bitbucket import Bitbucket
from omniqa.adapters.gitlab import GitLab
from omniqa.adapters.rest import Rest
from omniqa.core.errors import Conflict, Forbidden, Invalid, NotFound, Unavailable
from omniqa.modules.integrations.connections import base_url
from omniqa.modules.notifications import safe_http

GL = "https://gitlab.com/api/v4"
SHOP = f"{GL}/projects/acme%2Fshop"
BASE, HEAD = "a" * 40, "b" * 40
BRANCH = "omniqa/fix-1"


@pytest.fixture(autouse=True)
def plain_network(monkeypatch):
    monkeypatch.setattr(safe_http, "public_address", lambda host, port: host)
    monkeypatch.setattr("omniqa.adapters.rest.time.sleep", lambda _s: None)


def lab(**kw):
    return GitLab(gitlab.CLOUD, "glpat-secret", **kw)


@respx.mock
def test_revoked_access_is_reported_and_the_token_is_not_shown():
    refused = []
    respx.get(f"{GL}/projects").respond(401, json={"message": "401 Unauthorized"})
    with pytest.raises(Forbidden) as e:
        lab(on_refused=lambda: refused.append(1)).list_repositories()
    assert refused == [1] and e.value.code == "gitlab_refused" and "glpat" not in e.value.message


@respx.mock
def test_reads_are_repeated_and_writes_are_not():
    rest = Rest("X", "x", "https://x.example.com", {})
    read = respx.get("https://x.example.com/a").respond(503)
    write = respx.post("https://x.example.com/a").respond(503)
    for method in ("GET", "POST"):
        with pytest.raises(Unavailable):
            rest.call(method, "/a")
    assert (read.call_count, write.call_count) == (3, 1)


@respx.mock
def test_the_credential_does_not_follow_a_link_to_another_host():
    respx.get(f"{BB}/user/workspaces").respond(json={"values": [], "next": "https://evil.example.com/x"})
    with pytest.raises(Unavailable):
        Bitbucket("t").list_repositories()


def test_private_addresses_are_refused(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr("socket.getaddrinfo", lambda host, port, *a, **k: [(2, 1, 6, "", ("169.254.169.254", port))])
    with pytest.raises(Invalid) as e:
        GitLab("https://gitlab.example.com", "t").list_repositories()
    assert e.value.code == "address_not_allowed"


@pytest.mark.parametrize("url", ["http://gitlab.example.com", "https://127.0.0.1", "https://localhost", "https://10.0.0.5/gitlab",
                                 "https://user:pw@gitlab.example.com", "https://gitlab.example.com:22", "https://[::1]"])
def test_self_managed_address_must_be_public_https(url):
    with pytest.raises((Invalid, safe_http.DeliveryBlocked)):
        base_url(url)


def test_self_managed_address_may_have_a_path():
    assert base_url("https://Git.example.com/lab/") == "https://git.example.com/lab"
    assert base_url(None) == gitlab.CLOUD


@respx.mock
def test_gitlab_merge_request_is_reused_and_only_from_our_branches():
    found = respx.get(f"{SHOP}/merge_requests").respond(json=[])
    made = respx.post(f"{SHOP}/merge_requests").respond(201, json={"iid": 4, "web_url": "https://gitlab.com/acme/shop/-/merge_requests/4"})
    pr = lab().open_pull_request("acme/shop", BRANCH, "main", "Fix", "Body")
    assert (pr.number, pr.created) == (4, True) and found.called
    sent = json.loads(made.calls[0].request.content)
    assert (sent["source_branch"], sent["target_branch"]) == (BRANCH, "main")
    with pytest.raises(Invalid):
        lab().open_pull_request("acme/shop", "main", "main", "Fix", "Body")


@respx.mock
def test_read_only_access_never_writes():
    for host in (lab(write=False), Bitbucket("t", write=False)):
        for act in (lambda h: h.open_pull_request("acme/shop", BRANCH, "main", "t", "b"),
                    lambda h: h.create_branch_with_patch("acme/shop", BASE, BRANCH, {"a": "b"}, "m"),
                    lambda h: h.set_status("acme/shop", HEAD, "passed", title="t", summary="s", url="https://x"),
                    lambda h: h.upsert_comment("acme/shop", 1, "n", "b")):
            with pytest.raises((Forbidden, Conflict)):
                act(host)
    assert not respx.calls


@respx.mock
def test_gitlab_files_and_project_names_are_escaped():
    route = respx.get(f"{SHOP}/repository/files/src%2Fa%20b.py").respond(json={"content": base64.b64encode(b"x = 1").decode()})
    assert lab().get_file("acme/shop", "src/a b.py", BASE) == "x = 1" and route.called
    for name in ("shop", "../x", "a//b"):
        with pytest.raises(Invalid):
            lab().clone_url(name)


@respx.mock
def test_gitlab_comment_is_updated_in_place():
    respx.get(f"{GL}/user").respond(json={"id": 1})
    notes = respx.get(f"{SHOP}/merge_requests/3/notes")
    notes.respond(json=[])
    made = respx.post(f"{SHOP}/merge_requests/3/notes").respond(201, json={"id": 9})
    lab().upsert_comment("acme/shop", 3, "omniqa-result", "one")
    body = json.loads(made.calls[0].request.content)["body"]
    notes.respond(json=[{"id": 8, "body": body, "system": False, "author": {"id": 2}},  # a person pasted it
                        {"id": 9, "body": body, "system": False, "author": {"id": 1}}])
    put = respx.put(f"{SHOP}/merge_requests/3/notes/9").respond(json={"id": 9})
    lab().upsert_comment("acme/shop", 3, "omniqa-result", "two")
    assert put.called and made.call_count == 1


@respx.mock
def test_bitbucket_resolves_short_commits_and_accepts_them_for_a_status():
    respx.get(f"{BB}/repositories/acme/shop/commit/{HEAD[:12]}").respond(json={"hash": HEAD})
    status = respx.post(f"{BB}/repositories/acme/shop/commit/{HEAD[:12]}/statuses/build").respond(201, json={})
    b = Bitbucket("t")
    assert b.full_sha("acme/shop", HEAD[:12]) == HEAD
    b.set_status("acme/shop", HEAD[:12], "failed", title="t", summary="s", url="https://qa.example.com")
    assert json.loads(status.calls[0].request.content)["state"] == "FAILED"
    with pytest.raises(Invalid):
        b.set_status("acme/shop", "../../x", "failed", title="t", summary="s", url="https://qa.example.com")


@respx.mock
def test_bitbucket_keeps_the_executable_bit_and_refuses_links():
    repo = f"{BB}/repositories/acme/shop"
    respx.get(f"{repo}/refs/branches/{BRANCH}").mock(side_effect=[
        respx.MockResponse(404, json={}), respx.MockResponse(200, json={"target": {"hash": HEAD}})])
    respx.get(f"{repo}/src/{BASE}/run.sh").respond(json={"type": "commit_file", "attributes": ["executable"]})
    respx.get(f"{repo}/src/{BASE}/link").respond(json={"type": "commit_file", "attributes": ["link"]})
    made = respx.post(f"{repo}/src").respond(201)
    assert Bitbucket("t").create_branch_with_patch("acme/shop", BASE, BRANCH, {"run.sh": "echo 1\n"}, "Fix") == HEAD
    body = made.calls[0].request.content.decode()
    assert 'x-attributes="executable"' in body and BASE in body and "echo 1" in body
    respx.get(f"{repo}/refs/branches/omniqa/fix-2").respond(404, json={})
    with pytest.raises(Invalid):
        Bitbucket("t").create_branch_with_patch("acme/shop", BASE, "omniqa/fix-2", {"link": "x"}, "Fix")
    assert made.call_count == 1


@respx.mock
def test_missing_things_are_not_found():
    respx.get(f"{SHOP}/repository/branches/main").respond(404, json={"message": "404 Branch Not Found"})
    with pytest.raises(NotFound):
        lab().branch_sha("acme/shop", "main")
