"""Model providers. One operation: system + user text in, JSON matching a schema out."""

from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol

from ...core.config import get_settings


class LLMError(Exception):
    """`retryable` tells the runner whether the same request may succeed later."""

    def __init__(self, message: str, *, retryable: bool = False, input_tokens: int = 0, output_tokens: int = 0):
        super().__init__(message)
        self.retryable = retryable
        self.input_tokens, self.output_tokens = input_tokens, output_tokens


@dataclass
class LLMReply:
    text: str  # JSON; the caller validates it
    model: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLMProvider(Protocol):
    name: str

    def complete(self, *, model_class: str, system: str, user: str, schema: dict[str, Any],
                 max_output_tokens: int, timeout: float) -> LLMReply: ...


_DROP = {"title", "default", "examples", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
         "minLength", "maxLength", "pattern", "minItems", "maxItems", "uniqueItems", "format"}


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """The subset that constrained decoding accepts: closed objects, every property required, no size limits.
    The dropped limits still apply, because the reply is validated against the Pydantic model."""

    def walk(node: Any, *, names: bool = False) -> Any:
        if isinstance(node, list):
            return [walk(x) for x in node]
        if not isinstance(node, dict):
            return node
        if names:  # keys are property names, not schema keywords
            return {k: walk(v) for k, v in node.items()}
        out = {k: walk(v, names=k in ("properties", "$defs")) for k, v in node.items() if k not in _DROP}
        if "properties" in out:
            out["additionalProperties"] = False
            out["required"] = list(out["properties"])
        return out

    return walk(deepcopy(schema))


@lru_cache
def get_provider() -> LLMProvider | None:
    """None when no provider is configured; every caller has a deterministic path for that case."""
    s = get_settings()
    kind = s.llm_provider
    if kind in ("", "none"):
        return None
    if kind == "anthropic":
        from .anthropic_provider import DEFAULT_MODEL, AnthropicProvider

        main = s.llm_model_reasoning or DEFAULT_MODEL
        return AnthropicProvider(s.llm_api_key.get_secret_value() or None, s.llm_base_url, main, s.llm_model_small or main)
    if kind in ("openai_compatible", "ollama"):
        from .openai_compatible import OpenAICompatibleProvider

        base = s.llm_base_url or ("http://127.0.0.1:11434/v1" if kind == "ollama" else "")
        if not base or not s.llm_model_reasoning:
            raise RuntimeError(f"{kind} needs OMNIQA_LLM_MODEL_REASONING" + ("" if base else " and OMNIQA_LLM_BASE_URL"))
        return OpenAICompatibleProvider(kind, base, s.llm_api_key.get_secret_value(), s.llm_model_reasoning,
                                        s.llm_model_small or s.llm_model_reasoning)
    raise RuntimeError(f"Unknown OMNIQA_LLM_PROVIDER {kind!r}")
