"""Any server with the /chat/completions API and JSON schema output: OpenRouter, vLLM, Ollama, gateways."""

import base64
from collections.abc import Sequence
from typing import Any

import httpx

from .base import LLMError, LLMImage, LLMReply, strict_schema


class OpenAICompatibleProvider:
    def __init__(self, name: str, base_url: str, api_key: str, reasoning: str, small: str, vision: str = "auto"):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.models = {"reasoning": reasoning, "small": small}
        self.vision = vision
        self._reads_images: dict[str, bool] = {}

    def accepts_images(self, model_class: str) -> bool:
        """Ollama and OpenRouter publish it. Other servers do not, so there OMNIQA_LLM_VISION has to say yes."""
        if self.vision != "auto":
            return self.vision == "yes"
        model = self.models[model_class]
        if model not in self._reads_images:
            try:
                if self.name == "ollama":
                    r = httpx.post(f"{self.base_url.removesuffix('/v1')}/api/show", json={"model": model}, headers=self.headers, timeout=15)
                    found = "vision" in (r.raise_for_status().json().get("capabilities") or [])
                else:
                    r = httpx.get(f"{self.base_url}/models", headers=self.headers, timeout=15)
                    known = next((m for m in r.raise_for_status().json()["data"] if m.get("id") == model), {})
                    found = "image" in ((known.get("architecture") or {}).get("input_modalities") or [])
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):  # asked again next time
                return False
            self._reads_images[model] = found
        return self._reads_images[model]

    def complete(self, *, model_class: str, system: str, user: str, schema: dict[str, Any],
                 max_output_tokens: int, timeout: float, images: Sequence[LLMImage] = ()) -> LLMReply:
        model = self.models[model_class]
        content: list[dict[str, Any]] = []
        for i in images:
            url = f"data:{i.media_type};base64,{base64.standard_b64encode(i.data).decode()}"
            content += [{"type": "text", "text": f"{i.label}:"}, {"type": "image_url", "image_url": {"url": url}}]
        body = {
            "model": model, "max_tokens": max_output_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": [*content, {"type": "text", "text": user}] if content else user}],
            "response_format": {"type": "json_schema",
                                "json_schema": {"name": "result", "strict": True, "schema": strict_schema(schema)}},
        }
        try:
            r = httpx.post(f"{self.base_url}/chat/completions", json=body, headers=self.headers, timeout=timeout)
            r.raise_for_status()
            d = r.json()
            choice = d["choices"][0]
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            raise LLMError(f"{self.name} API error {code}", retryable=code == 429 or code >= 500) from e
        except httpx.HTTPError as e:
            raise LLMError(f"Could not reach the {self.name} API", retryable=True) from e
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise LLMError(f"{self.name} returned an unexpected response", retryable=True) from e
        usage = d.get("usage") or {}
        tokens = {"input_tokens": usage.get("prompt_tokens") or 0, "output_tokens": usage.get("completion_tokens") or 0}
        if choice.get("finish_reason") not in ("stop", None):
            raise LLMError(f"No usable output: {choice['finish_reason']}", **tokens)
        return LLMReply(choice["message"].get("content") or "", d.get("model", model), **tokens)
