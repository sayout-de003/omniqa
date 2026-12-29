"""The connection for AI agents: the protocol, and what an agent cannot do."""

import io
import json

import httpx
import pytest
from omniqa.modules.scenarios.service import assumed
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


def use(name, **given):
    return {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": given}}


def test_the_handshake(talk):
    first, tools, bad, unknown = talk({"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
                                      {"method": "notifications/initialized"}, {"id": 2, "method": "tools/list"}, "{oops", {"id": 3, "method": "x"})
    assert first["result"]["protocolVersion"] == "2025-03-26" and "untrusted" in first["result"]["instructions"]
    assert {t["name"] for t in tools["result"]["tools"]} == {t.name for t in TOOLS}
    assert bad["error"]["code"] == -32700 and unknown["error"]["code"] == -32601


def test_an_agent_gets_no_tool_that_decides():
    assert not [t.name for t in TOOLS if any(w in t.name for w in ("approve", "confirm", "dismiss", "reject", "delete", "rule"))]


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
