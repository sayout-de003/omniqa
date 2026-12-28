"""Jira, Linear and the rules that keep both sides of a linked finding the same."""

import json
import uuid

import pytest
import respx
from omniqa.adapters.trackers import LINEAR, Jira, Linear, Section, adf, check_site, markdown
from omniqa.core.errors import Conflict, Forbidden, Invalid, NotFound
from omniqa.modules.issues.service import reconcile
from omniqa.modules.notifications import safe_http
from omniqa.modules.notifications.service import teams_message

SITE = "https://acme.atlassian.net"
JIRA = f"{SITE}/rest/api/3"
GQL = f"{LINEAR}/graphql"


@pytest.fixture(autouse=True)
def plain_network(monkeypatch):
    monkeypatch.setattr(safe_http, "public_address", lambda host, port: host)
    monkeypatch.setattr("omniqa.adapters.rest.time.sleep", lambda _s: None)


def jira(**kw):
    return Jira(SITE, SITE, "a@example.com", "token", **kw)


def issue(category="new", resolution=None):
    return {"id": "10", "key": "SHOP-1", "fields": {"status": {"name": "S", "statusCategory": {"key": category}},
                                                   "resolution": {"name": resolution} if resolution else None}}


@pytest.mark.parametrize("url", ["https://acme.atlassian.net.evil.com", "http://acme.atlassian.net", "https://127.0.0.1", "acme.atlassian.net/x",
                                 "https://a@acme.atlassian.net", "https://jira.example.com"])
def test_only_jira_cloud_sites(url):
    with pytest.raises(Invalid):
        check_site(url)


def test_site_may_be_written_short():
    assert check_site(" Acme.atlassian.net/ ") == SITE


@respx.mock
def test_a_scoped_token_uses_the_gateway():
    cloud = str(uuid.uuid4())
    respx.get(f"{JIRA}/project/search").respond(401)
    respx.get(f"{SITE}/_edge/tenant_info").respond(json={"cloudId": cloud})
    respx.get(f"https://api.atlassian.com/ex/jira/{cloud}/rest/api/3/project/search").respond(
        json={"values": [{"key": "SHOP", "name": "Shop"}], "isLast": True})
    assert Jira.connect(SITE, "a@example.com", "t").api_base.endswith(cloud)


@respx.mock
def test_jira_issue_has_the_reference_and_plain_text():
    respx.get(f"{JIRA}/issue/createmeta/SHOP/issuetypes").respond(json={"issueTypes": [
        {"id": "1", "name": "Story"}, {"id": "2", "name": "Bug"}, {"id": "3", "name": "Sub-task", "subtask": True}]})
    made = respx.post(f"{JIRA}/issue").respond(201, json={"id": "10", "key": "SHOP-1"})
    respx.get(f"{JIRA}/issue/10").respond(json=issue())
    got = jira().create("SHOP", "Bad\nprice", [Section("Actual", "[x](https://evil)")], "https://qa.example.com/f", "omniqa-find_1")
    fields = json.loads(made.calls[0].request.content)["fields"]
    assert fields["issuetype"] == {"id": "2"} and fields["labels"] == ["omniqa-find_1"] and fields["summary"] == "Bad price"
    assert (got.key, got.url, got.state) == ("SHOP-1", f"{SITE}/browse/SHOP-1", "open")


@respx.mock
@pytest.mark.parametrize(("category", "resolution", "state"), [("done", None, "done"), ("done", "Won’t Do", "declined"),
                                                               ("done", "Duplicate", "declined"), ("indeterminate", None, "open")])
def test_jira_states(category, resolution, state):
    respx.get(f"{JIRA}/issue/10").respond(json=issue(category, resolution))
    assert jira().get("10").state == state


@respx.mock
def test_jira_takes_a_step_that_needs_no_form():
    step = lambda id_, key, fields=None: {"id": id_, "to": {"statusCategory": {"key": key}}, "fields": fields or {}}  # noqa: E731
    options = respx.get(f"{JIRA}/issue/10/transitions")
    options.respond(json={"transitions": [step("1", "done", {"resolution": {"required": True}}), step("2", "done")]})
    moved = respx.post(f"{JIRA}/issue/10/transitions").respond(204)
    respx.get(f"{JIRA}/issue/10").respond(json=issue("done"))
    assert jira().move("10", done=True).state == "done"
    assert json.loads(moved.calls[0].request.content) == {"transition": {"id": "2"}}
    options.respond(json={"transitions": [step("3", "indeterminate")]})
    with pytest.raises(Conflict):
        jira().move("10", done=True)


@respx.mock
def test_revoked_jira_token():
    refused = []
    respx.get(f"{JIRA}/issue/10").respond(401)
    with pytest.raises(Forbidden):
        jira(on_refused=lambda: refused.append(1)).get("10")
    assert refused


def test_a_key_cannot_change_the_path():
    for key in ("../x", "A-1?x=1", ""):
        with pytest.raises(Invalid):
            jira().get(key)


@respx.mock
def test_linear_errors_come_with_status_200():
    route = respx.post(GQL).respond(json={"errors": [{"message": "Entity not found: Issue"}]})
    assert Linear("k").find("omniqa-find_1") is None
    refused = []
    route.respond(400, json={"errors": [{"message": "Authentication required, not authenticated"}]})
    with pytest.raises(Forbidden):
        Linear("k", lambda: refused.append(1)).projects()
    assert refused and route.calls[0].request.headers["authorization"] == "k"


@respx.mock
def test_linear_create_has_a_stable_id():
    raw = {"id": "i", "identifier": "SHO-1", "url": "https://linear.app/x", "state": {"name": "Todo", "type": "unstarted"}}
    route = respx.post(GQL).respond(json={"data": {"issueCreate": {"issue": raw}}})
    for _ in range(2):
        assert Linear("k").create("team", "T", [Section("A", "b")], "https://qa.example.com", "omniqa-find_1").state == "open"
    ids = [json.loads(c.request.content)["variables"]["input"]["id"] for c in route.calls]
    assert ids[0] == ids[1] and uuid.UUID(ids[0]).version == 4


@respx.mock
def test_a_lost_answer_to_a_change_is_not_repeated():
    route = respx.post(GQL).respond(502)
    with pytest.raises(Exception, match="did not answer"):
        Linear("k").create("team", "T", [], "https://qa.example.com", "r")
    assert route.call_count == 1


@respx.mock
def test_linear_not_found():
    respx.post(GQL).respond(json={"errors": [{"message": "Entity not found: Issue"}]})
    with pytest.raises(NotFound):
        Linear("k").get("SHO-9")


def test_page_text_cannot_leave_its_block():
    text = "```\n[click](https://evil)"
    assert "\n````\n" + text + "\n````\n" in markdown([Section("Actual", text)], "https://qa.example.com")
    assert adf([Section("Actual", text)], "https://qa.example.com")["content"][1]["content"] == [{"type": "text", "text": text}]


@pytest.mark.parametrize(("finding", "before", "remote", "remote_before", "security", "expected"), [
    ("open", "open", "open", "open", False, ("open", None)),
    ("open", "open", "done", "open", False, ("fixed", None)),       # closed there: a claim that a run verifies
    ("open", "open", "done", "open", True, ("open", None)),         # not for security findings
    ("open", "open", "declined", "open", False, ("open", None)),
    ("fixed", "fixed", "open", "done", False, ("open", None)),      # reopened there
    ("verified_fixed", "fixed", "open", "open", False, ("verified_fixed", True)),
    ("verified_fixed", "fixed", "done", "open", False, ("verified_fixed", None)),
    ("open", "verified_fixed", "done", "done", False, ("open", False)),  # it came back
    ("open", "triaged", "done", "open", False, ("open", None)),     # both changed: the finding wins
    ("fixed", "open", "open", "open", False, ("fixed", None)),
    ("dismissed", "dismissed", "open", "done", False, ("dismissed", None)),
])
def test_one_step_of_the_sync(finding, before, remote, remote_before, security, expected):
    assert reconcile(finding, before, remote, remote_before, security=security) == expected


def test_the_sync_settles_after_one_step():
    states = ("open", "triaged", "fixed", "verified_fixed", "dismissed")
    for f in states:
        for before in states:
            for r in ("open", "done", "declined"):
                for r_before in ("open", "done", "declined"):
                    status, close = reconcile(f, before, r, r_before, security=False)
                    now = r if close is None else "done" if close else "open"
                    assert reconcile(status, status, now, now, security=False) == (status, None)


def test_teams_card_shows_page_text_as_text():
    p = {"title": "New [finding](https://evil)", "body": "one\n\ntwo", "url": "https://qa.example.com/f"}
    card = json.loads(teams_message(p))["attachments"][0]["content"]
    assert [b["type"] for b in card["body"]] == ["RichTextBlock"] * 3
    assert card["actions"][0]["url"] == p["url"]
