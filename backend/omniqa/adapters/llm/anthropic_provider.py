"""Claude through the official SDK, with structured outputs."""

import base64
from collections.abc import Sequence
from typing import Any

import anthropic

from .base import LLMError, LLMImage, LLMReply, strict_schema

DEFAULT_MODEL = "claude-opus-5-6"  # needs 30-day data retention; set another model for a zero-retention account

# Models whose safety classifiers can decline a request, and that support re-running it on a fallback model.
# QA prompts contain security findings, so false positives are to be expected.
_SERVER_FALLBACK = {"claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-6", "claude-sonnet-5-5",
                    "claude-fable-5-2", "claude-fable-5-1"}


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, api_key: str | None, base_url: str | None, reasoning: str, small: str, client: Any = None,
                 vision: str = "auto"):
        # The SDK retries rate limits, overload and connection errors itself.
        self.client = client or anthropic.Anthropic(api_key=api_key, base_url=base_url)
        self.models = {"reasoning": reasoning, "small": small}
        self.vision = vision
        self._reads_images: dict[str, bool] = {}

    def accepts_images(self, model_class: str) -> bool:
        if self.vision != "auto":
            return self.vision == "yes"
        model = self.models[model_class]
        if model not in self._reads_images:
            try:
                info = self.client.with_options(timeout=15).models.retrieve(model)
            except anthropic.APIError:  # asked again next time
                return False
            self._reads_images[model] = bool(info.capabilities and info.capabilities.image_input.supported)
        return self._reads_images[model]

    def complete(self, *, model_class: str, system: str, user: str, schema: dict[str, Any],
                 max_output_tokens: int, timeout: float, images: Sequence[LLMImage] = ()) -> LLMReply:
        model = self.models[model_class]
        # Pictures come before the text, each with its name.
        content: list[dict[str, Any]] = []
        for i in images:
            content += [{"type": "text", "text": f"{i.label}:"}, {"type": "image", "source": {
                "type": "base64", "media_type": i.media_type, "data": base64.standard_b64encode(i.data).decode()}}]
        kwargs: dict[str, Any] = {
            "model": model, "max_tokens": max_output_tokens, "system": system,
            "messages": [{"role": "user", "content": [*content, {"type": "text", "text": user}] if content else user}],
            "output_config": {"format": {"type": "json_schema", "schema": strict_schema(schema)},
                              "effort": "medium" if model_class == "reasoning" else "low"},
        }
        client = self.client.with_options(timeout=timeout)
        api = client.messages
        if model in _SERVER_FALLBACK:
            api = client.beta.messages
            kwargs |= {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        try:
            with api.stream(**kwargs) as stream:
                msg = stream.get_final_message()
        except anthropic.AuthenticationError as e:
            raise LLMError("The Anthropic credentials were rejected") from e
        except anthropic.RateLimitError as e:
            raise LLMError("Anthropic rate limit reached", retryable=True) from e
        except anthropic.APIStatusError as e:
            raise LLMError(f"Anthropic API error {e.status_code}", retryable=e.status_code >= 500) from e
        except anthropic.APIConnectionError as e:
            raise LLMError("Could not reach the Anthropic API", retryable=True) from e

        u = msg.usage
        used_in = u.input_tokens + (u.cache_creation_input_tokens or 0) + (u.cache_read_input_tokens or 0)
        if msg.stop_reason != "end_turn":  # refusal, max_tokens, schema_enforcement_failed: discard the content
            raise LLMError(f"No usable output: {msg.stop_reason}", retryable=msg.stop_reason == "schema_enforcement_failed",
                           input_tokens=used_in, output_tokens=u.output_tokens)
        texts = [b.text for b in msg.content if b.type == "text"]
        return LLMReply(texts[-1] if texts else "", msg.model, used_in, u.output_tokens)
