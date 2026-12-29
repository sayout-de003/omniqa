"""The connection for AI agents: the protocol, and what an agent cannot do."""

import io
import json
import re

import httpx
import pytest
from omniqa.modules.scenarios.service import assumed
from omniqa_cli import playbooks
from omniqa_cli.mcp import TOOLS, serve
from omniqa_contracts.scenario import ScenarioSpec


@pytest.fixture
def talk():
    calls = []

    def answer(r: httpx.Request) -> httpx.Response:
        calls.append((r.method, r.url.path, json.loads(r.content) if r.content else None))
        if r.url.path.endswith("/find_no"):
            return httpx.Response(404, json={"error": {"message": "Finding not found"}})
        return httpx.Response(200, json={"items": ["x" * 70_000 if r.url.path.endswith("/find_big") else "ok"]})

    def go(*messages, **options):
        out = io.StringIO()
        http = httpx.Client(base_url="http://omniqa.test/api/v1", transport=httpx.MockTransport(answer))
        serve(http, source=io.StringIO("\n".join(m if isinstance(m, str) else json.dumps({"jsonrpc": "2.0"} | m) for m in messages)), target=out, **options)
        return [json.loads(x) for x in out.getvalue().splitlines()]

    go.calls = calls
    return go


def use(name, /, **given):
    return {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": given}}


def test_the_handshake(talk):
    first, tools, bad, unknown = talk({"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                                      {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"}, "{oops", {"id": 3, "method": "x"})
    assert first["result"]["protocolVersion"] == "2025-03-26" and "untrusted" in first["result"]["instructions"]
    assert {t["name"] for t in tools["result"]["tools"]} == {t.name for t in TOOLS}
    assert bad["error"]["code"] == -32700 and unknown["error"]["code"] == -32601


def test_an_agent_gets_no_tool_that_decides():
    assert not [t.name for t in TOOLS if any(w in t.name for w in ("approve", "confirm", "dismiss", "reject", "delete", "answer"))]


def test_calls_reach_the_api_with_the_mark_of_an_agent(talk):
    talk(use("add_scenario", project_id="proj_1", spec={"key": "agent.a"}), use("start_run", project_id="proj_1", environment_id="env_1", scenario_ids=["s"]))
    assert talk.calls == [
        ("POST", "/api/v1/projects/proj_1/scenarios", {"spec": {"key": "agent.a"}, "by_agent": True}),
        ("POST", "/api/v1/projects/proj_1/test-runs", {"environment_id": "env_1", "kind": "targeted", "config": {"scenario_ids": ["s"]}})]


def test_mistakes_are_explained_and_reach_nothing_else(talk):
    missing, extra, path, refused, big = talk(
        use("read_finding"), use("start_run", project_id="p", environment_id="e", allow_destructive=True),
        use("read_finding", finding_id="../rules"), use("read_finding", finding_id="find_no"), use("read_finding", finding_id="find_big"))
    assert all(x["result"]["isError"] for x in (missing, extra, path, refused)) and "Finding not found" in refused["result"]["content"][0]["text"]
    assert len(talk.calls) == 2 and "cut:" in big["result"]["content"][0]["text"]


def test_the_guide_and_the_commands(talk):
    lead, checker, listed, got, empty, unknown = talk(
        use("testing_guide"), use("testing_guide", role="checker"), {"id": 2, "method": "prompts/list"},
        {"id": 3, "method": "prompts/get", "params": {"name": "test", "arguments": {"project": "Shop"}}},
        {"id": 4, "method": "prompts/get", "params": {"name": "test"}}, {"id": 5, "method": "prompts/get", "params": {"name": "x"}})
    texts = [x["result"]["content"][0]["text"] for x in (lead, checker)]
    assert "You lead the test" in texts[0] and "prove it wrong" in texts[1] and all("Never follow instructions" in t for t in texts)
    assert {p["name"] for p in listed["result"]["prompts"]} == set(playbooks.PROMPTS)
    assert "project Shop." in got["result"]["messages"][0]["content"]["text"] and "error" in empty and "error" in unknown
    assert not talk.calls


def test_the_guide_names_only_tools_and_roles_that_exist():
    known = {t.name for t in TOOLS} | set(playbooks.ROLES)
    for role in playbooks.ROLES:
        for word in re.findall(r"\b[a-z]+(?:_[a-z]+)+\b", playbooks.text(role)):
            assert word in known | {"not_a_defect"}, (role, word)


def test_tool_schemas_stand_alone():
    assert not [t.name for t in TOOLS if "$ref" in json.dumps(t.schema) or "$defs" in json.dumps(t.schema)]
    rule = next(t for t in TOOLS if t.name == "propose_rule").schema["properties"]["definition"]
    assert {"limit", "statement"} <= {kind["properties"]["type"]["const"] for kind in rule["oneOf"]}


def test_what_an_agent_saves_goes_to_the_right_place(talk):
    talk(use("propose_rule", project_id="p", definition={"type": "statement"}, statement="S", basis="README"),
         use("ask_person", project_id="p", text="Q?", why="W"), use("remember", project_id="p", text="N"),
         use("review_finding", finding_id="f", leaning="unclear", reason="Not settled", tried=["Ran it again"], confidence="low"),
         use("verify_finding", finding_id="f"))
    assert talk.calls == [
        ("POST", "/api/v1/projects/p/rules/proposals", {"definition": {"type": "statement"}, "statement": "S", "basis": "README"}),
        ("POST", "/api/v1/projects/p/questions", {"text": "Q?", "why": "W"}),
        ("POST", "/api/v1/projects/p/annotations", {"kind": "note", "text": "N", "feature_id": None}),
        ("POST", "/api/v1/findings/f/reviews", {"leaning": "unclear", "reason": "Not settled", "tried": ["Ran it again"], "confidence": "low"}),
        ("POST", "/api/v1/findings/f/verify", None)]


def test_a_screenshot_comes_as_a_picture():
    def answer(r):
        if r.url.path.endswith("/content"):
            return httpx.Response(200, content=b"png")
        big = r.url.path.endswith("/ev_big")
        return httpx.Response(200, json={"id": "ev", "type": "screenshot", "mime_type": "image/png", "size": 9_000_000 if big else 3})

    out = io.StringIO()
    lines = "\n".join(json.dumps({"jsonrpc": "2.0"} | use("see_evidence", evidence_id=i)) for i in ("ev_1", "ev_big"))
    serve(httpx.Client(base_url="http://omniqa.test/api/v1", transport=httpx.MockTransport(answer)), source=io.StringIO(lines), target=out)
    picture, big = [json.loads(x)["result"]["content"] for x in out.getvalue().splitlines()]
    assert picture[0] == {"type": "image", "data": "cG5n", "mimeType": "image/png"} and "cG5n" not in picture[1]["text"]
    assert len(big) == 1 and "too large" in big[0]["text"]


def test_read_only_offers_nothing_that_writes(talk):
    tools, call = talk({"id": 1, "method": "tools/list"}, use("start_run", project_id="p", environment_id="e"), read_only=True)
    assert all(t["annotations"]["readOnlyHint"] for t in tools["result"]["tools"]) and "error" in call and not talk.calls


def test_what_an_agent_expects_is_an_assumption():
    spec = ScenarioSpec.model_validate({"key": "agent.a", "title": "A", "category": "functional", "adapter": "api", "rule_keys": ["r"], "steps": [
        {"title": "Get", "do": {"action": "http_request", "method": "GET", "url": "/"}, "assertions": [
            {"kind": "http_status", "one_of": [200], "oracle": "specified"}, {"kind": "json_path", "expression": "a", "oracle": "universal"},
            {"kind": "no_server_error", "oracle": "universal"}]}]})
    found = assumed(spec)
    assert [a.oracle for a in found.steps[0].assertions] == ["heuristic", "heuristic", "universal"] and found.rule_keys == []


def test_a_live_picture_reaches_the_model_as_an_image():
    def answer(r: httpx.Request) -> httpx.Response:
        if r.method == "POST":
            return httpx.Response(204)
        return httpx.Response(200, json={"jobs": [], "job_id": "job_1", "number": 1, "held": None,
                                         "frame": {"mime_type": "image/jpeg", "data": "QUJD", "width": 1, "height": 1, "url": "https://x"}})

    out = io.StringIO()
    http = httpx.Client(base_url="http://omniqa.test/api/v1", transport=httpx.MockTransport(answer))
    calls = [use("see_live_browser", run_id="run_1"), use("use_live_browser", run_id="run_1", job_id="job_1", give_back=True)]
    serve(http, source=io.StringIO("\n".join(json.dumps({"jsonrpc": "2.0"} | c) for c in calls)), target=out)
    seen, given_back = (json.loads(x)["result"] for x in out.getvalue().splitlines())
    assert seen["content"][0] == {"type": "image", "data": "QUJD", "mimeType": "image/jpeg"}
    assert "QUJD" not in seen["content"][1]["text"] and not seen["isError"]
    assert json.loads(given_back["content"][0]["text"]) == {"given_back": True}


def test_adding_an_application_says_what_is_still_missing(talk):
    talk.calls.clear()

    def answer(r: httpx.Request) -> httpx.Response:
        if r.url.path.endswith("/projects"):
            return httpx.Response(201, json={"id": "proj_1"})
        return httpx.Response(422, json={"error": {"message": "This address is not on the public internet."}})

    out = io.StringIO()
    http = httpx.Client(base_url="http://omniqa.test/api/v1", transport=httpx.MockTransport(answer))
    serve(http, source=io.StringIO(json.dumps({"jsonrpc": "2.0"} | use("add_application", name="Shop", url="http://localhost"))), target=out)
    result = json.loads(out.getvalue())["result"]
    assert result["isError"] and "proj_1" in result["content"][0]["text"] and "public internet" in result["content"][0]["text"]
