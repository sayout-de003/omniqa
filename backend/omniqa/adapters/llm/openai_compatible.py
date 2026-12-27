"""Any server with the /chat/completions API and JSON schema output: OpenRouter, vLLM, Ollama, gateways."""

from typing import Any

import httpx

from .base import LLMError, LLMReply, strict_schema


class OpenAICompatibleProvider:
    def __init__(self, name: str, base_url: str, api_key: str, reasoning: str, small: str):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.models = {"reasoning": reasoning, "small": small}

    def complete(self, *, model_class: str, system: str, user: str, schema: dict[str, Any],
                 max_output_tokens: int, timeout: float) -> LLMReply:
        model = self.models[model_class]
        body = {
            "model": model, "max_tokens": max_output_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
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
