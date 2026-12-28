import base64
import io
import json
from types import SimpleNamespace

import httpx
import pytest
import respx
from omniqa.adapters.llm.anthropic_provider import AnthropicProvider
from omniqa.adapters.llm.base import MAX_IMAGE_EDGE, LLMImage, LLMReply, prepare_image
from omniqa.adapters.llm.openai_compatible import OpenAICompatibleProvider
from omniqa.agents import runner
from omniqa.agents.contracts import ROOT_CAUSE, UX_REVIEW
from PIL import Image
from test_intelligence_paths_and_llm import ARGS, FakeClient


def png(width=80, height=60):
    out = io.BytesIO()
    Image.new("RGB", (width, height), "#336699").save(out, "PNG")
    return out.getvalue()


IMAGE = prepare_image(png(), "s1")


def test_pictures_are_scaled_and_everything_else_is_refused():
    big = prepare_image(png(3000, 1000), "s1")
    assert (big.width, big.media_type) == (MAX_IMAGE_EDGE, "image/png") and big.height < 1000
    assert LLMImage(b"", "image/png", "x", 1000, 1000).tokens == 36 * 36
    for data in (b"", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"%PDF-1.7", png()[:40]):
        assert prepare_image(data, "s1") is None


def test_anthropic_gets_the_picture_before_the_text():
    c = FakeClient()
    p = AnthropicProvider(None, None, "m", "m", client=c)
    p.complete(**ARGS, images=[IMAGE])
    p.complete(**ARGS)
    content = c.calls[0][1]["messages"][0]["content"]
    picture = next(x for x in content if x["type"] == "image")
    assert picture["source"] == {"type": "base64", "media_type": "image/png", "data": base64.b64encode(IMAGE.data).decode()}
    assert "s1" in content[0]["text"] and content[-1] == {"type": "text", "text": "u"}
    assert "image" not in json.dumps(c.calls[1][1]["messages"])


@respx.mock
def test_openai_compatible_servers_get_a_data_url():
    route = respx.post("http://llm.test/v1/chat/completions").respond(json={"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})
    OpenAICompatibleProvider("ollama", "http://llm.test/v1", "", "big", "small").complete(**ARGS, images=[IMAGE])
    content = json.loads(route.calls[0].request.content)["messages"][-1]["content"]
    assert next(x for x in content if x["type"] == "image_url")["image_url"]["url"].startswith("data:image/png;base64,")
    assert content[-1] == {"type": "text", "text": "u"}


@respx.mock
def test_ollama_is_asked_once_whether_the_model_can_see():
    route = respx.post("http://llm.test/api/show").respond(json={"capabilities": ["completion", "vision"]})
    p = OpenAICompatibleProvider("ollama", "http://llm.test/v1", "", "big", "small")
    assert p.accepts_images("reasoning") and p.accepts_images("reasoning") and route.call_count == 1


@respx.mock
def test_not_knowing_counts_as_not_seeing():
    respx.post("http://llm.test/api/show").mock(side_effect=httpx.ConnectError("down"))
    assert not OpenAICompatibleProvider("ollama", "http://llm.test/v1", "", "big", "small").accepts_images("reasoning")
    assert OpenAICompatibleProvider("other", "http://llm.test/v1", "", "big", "small", vision="yes").accepts_images("small")
    assert not OpenAICompatibleProvider("ollama", "http://llm.test/v1", "", "big", "small", vision="no").accepts_images("small")


CONTEXT = {"goal": "g", "steps": [], "screens": [], "open_questions": []}
IDS = {"organization_id": "o", "project_id": "p"}


def provider(monkeypatch, *, sees, tokens=0):
    calls = []

    def complete(**kw):
        calls.append(kw)
        return LLMReply(text='{"answers": [], "concerns": []}', input_tokens=tokens, output_tokens=1, model="m")

    p = SimpleNamespace(name="fake", complete=complete, **({} if sees is None else {"accepts_images": lambda _: sees}))
    monkeypatch.setattr(runner, "get_provider", lambda: p)
    return calls


@pytest.mark.parametrize("sees", [False, None])
def test_a_model_that_cannot_see_is_never_asked(monkeypatch, sees):
    calls = provider(monkeypatch, sees=sees)
    assert not runner.can_read_images(UX_REVIEW)
    assert runner.run_agent(None, UX_REVIEW, CONTEXT, **IDS, images=[IMAGE]) is None and calls == []


def test_a_contract_has_to_allow_pictures(monkeypatch):
    provider(monkeypatch, sees=True)
    assert runner.can_read_images(UX_REVIEW) and not runner.can_read_images(ROOT_CAUSE)
    for contract, images in ((ROOT_CAUSE, [IMAGE]), (UX_REVIEW, [IMAGE] * 5)):
        with pytest.raises(ValueError, match="images"):
            runner.run_agent(None, contract, {}, **IDS, images=images)


def test_pictures_are_metered_when_the_server_reports_nothing(monkeypatch):
    from omniqa.modules.usage import service as usage

    used, events = {}, []
    monkeypatch.setattr(usage, "remaining_budget", lambda *_, **__: {})
    monkeypatch.setattr(usage, "record_usage", lambda _db, *, meter, quantity, **__: used.update({meter: quantity}))
    calls = provider(monkeypatch, sees=True)
    assert runner.run_agent(SimpleNamespace(add=events.append), UX_REVIEW, CONTEXT, **IDS, images=[IMAGE]) is not None
    assert calls[0]["images"] == [IMAGE] and used["llm_input_tokens"] == IMAGE.tokens > 0
    assert events[0].data["images"] == 1
