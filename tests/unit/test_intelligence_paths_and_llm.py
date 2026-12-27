import json
from types import SimpleNamespace

import httpx
import pytest
import respx
from omniqa.adapters.llm.anthropic_provider import AnthropicProvider
from omniqa.adapters.llm.base import LLMError, strict_schema
from omniqa.adapters.llm.openai_compatible import OpenAICompatibleProvider
from omniqa.agents.contracts import CONTRACTS, ScenarioProposals
from omniqa.agents.runner import redact
from omniqa.modules.knowledge_graph.paths import area, endpoint_key, match, normalize


@pytest.mark.parametrize("path", ["/items/{item_id}", "/items/:id", "/items/<int:id>", "/items/42", "/items/[id]", "/items/42?x=1"])
def test_every_parameter_syntax_has_one_form(path):
    assert normalize(path) == "/items/{}"


def test_match_prefers_literals_and_reports_partial_matches():
    templates = ["/items/{id}", "/items/export", "/{anything}/{id}"]
    assert match("/items/export", templates) == ("/items/export", True)
    assert match("/items/7", templates) == ("/items/{id}", True)
    assert match("/api/v1/items/7", templates) == ("/items/{id}", False)
    assert match("/other", ["/items"]) is None
    assert match("/a/b", ["/"]) is None


def test_ui_and_api_paths_share_a_feature():
    assert {area(p)[0] for p in ("/items", "/items/new", "/api/v1/items/{id}", "/items/3/edit")} == {"area.item"}
    assert area("/admin/users")[0] == "area.admin/user"
    assert area("/login")[0] == area("/api/auth/login")[0] == "auth.login"
    assert area("/") == ("home", "Home")
    assert endpoint_key("get", "/a/:id") == "GET /a/{}"


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


@pytest.mark.parametrize("contract", CONTRACTS.values(), ids=lambda c: c.name)
def test_agent_schemas_are_closed_and_keep_property_names(contract):
    schema = strict_schema(contract.output.model_json_schema())
    objects = [n for n in _walk(schema) if n.get("type") == "object"]
    assert objects and all(o["additionalProperties"] is False and o["required"] == list(o["properties"]) for o in objects)
    assert not any("maxItems" in n or "maxLength" in n for n in _walk(schema))


def test_a_property_called_title_survives():
    assert "title" in strict_schema(ScenarioProposals.model_json_schema())["$defs"]["ProposedScenario"]["properties"]


def test_secrets_are_removed_before_text_leaves():
    text = 'password = "hunter2hunter2" ghp_abcdefghijklmnopqrstuvwxyz postgres://app:s3cret@db/x AKIAABCDEFGHIJKLMNOP'
    clean = redact(text)
    assert not any(s in clean for s in ("hunter2", "ghp_abc", "s3cret", "AKIAABC"))
    assert "postgres://app:" in clean
    assert "hunter2" not in redact(json.dumps({"code": 'password = "hunter2hunter2"'}))  # quotes arrive escaped


ARGS = {"model_class": "reasoning", "system": "s", "user": "u", "schema": {"type": "object", "properties": {}}, "max_output_tokens": 10, "timeout": 5}


@respx.mock
def test_openai_compatible_reply_and_errors():
    p = OpenAICompatibleProvider("ollama", "http://llm.test/v1", "", "big", "small")
    route = respx.post("http://llm.test/v1/chat/completions")
    route.respond(json={"model": "big", "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}], "usage": {"prompt_tokens": 7, "completion_tokens": 2}})
    r = p.complete(**ARGS)
    assert (r.text, r.input_tokens, r.output_tokens) == ("{}", 7, 2)
    assert json.loads(route.calls[0].request.content)["response_format"]["json_schema"]["strict"] is True
    for response, retryable in ((httpx.Response(429), True), (httpx.Response(401), False), (httpx.Response(200, json={}), True)):
        route.mock(return_value=response)
        with pytest.raises(LLMError) as e:
            p.complete(**ARGS)
        assert e.value.retryable is retryable
    route.respond(json={"choices": [{"finish_reason": "length", "message": {"content": "{"}}], "usage": {"completion_tokens": 10}})
    with pytest.raises(LLMError) as e:
        p.complete(**ARGS)
    assert e.value.output_tokens == 10


class FakeClient:
    """The two entry points of the SDK that the provider uses."""

    def __init__(self, stop_reason="end_turn"):
        self.calls = []
        self.messages = SimpleNamespace(stream=lambda **kw: self._stream("messages", kw))
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=lambda **kw: self._stream("beta", kw)))
        self.reply = SimpleNamespace(
            stop_reason=stop_reason, model="served", content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text='{"a": 1}')],
            usage=SimpleNamespace(input_tokens=5, output_tokens=3, cache_creation_input_tokens=None, cache_read_input_tokens=2))

    def with_options(self, **kw):
        return self

    def _stream(self, api, kw):
        from contextlib import nullcontext

        self.calls.append((api, kw))
        return nullcontext(SimpleNamespace(get_final_message=lambda: self.reply))


def test_anthropic_request_shape_and_usage():
    c = FakeClient()
    r = AnthropicProvider(None, None, "claude-opus-5-6", "claude-haiku-5-5", client=c).complete(**ARGS)
    api, kw = c.calls[0]
    assert (r.text, r.input_tokens, r.output_tokens) == ('{"a": 1}', 7, 3)
    assert api == "beta" and kw["fallbacks"] == "default"
    assert kw["output_config"]["format"]["type"] == "json_schema"
    assert not {"temperature", "tools", "thinking"} & kw.keys()
    AnthropicProvider(None, None, "claude-opus-5-6", "claude-haiku-5-5", client=c).complete(**ARGS | {"model_class": "small"})
    assert c.calls[1][0] == "messages" and "fallbacks" not in c.calls[1][1]


@pytest.mark.parametrize(("reason", "retryable"), [("refusal", False), ("max_tokens", False), ("schema_enforcement_failed", True)])
def test_anthropic_output_is_discarded_unless_the_turn_ended(reason, retryable):
    with pytest.raises(LLMError) as e:
        AnthropicProvider(None, None, "m", "m", client=FakeClient(reason)).complete(**ARGS)
    assert e.value.retryable is retryable and e.value.output_tokens == 3
