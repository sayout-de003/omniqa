"""Model providers. One operation: system and user text, with pictures if the model reads them, in; JSON that matches
a schema out."""

import io
import warnings
from collections.abc import Sequence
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


# Anthropic scales a longer edge down to 1568 px on its standard tier, so more only costs time. Amazon Bedrock takes 5 MB
# of base64 per picture, the lowest limit of the documented platforms; that is 3.75 MB of bytes.
MAX_IMAGE_EDGE = 1568
MAX_IMAGE_BYTES = 3_750_000


@dataclass(frozen=True)
class LLMImage:
    """Made by `prepare_image` only, so that every picture is within the limits and carries no metadata."""

    data: bytes
    media_type: str
    label: str  # how the text of the request refers to it
    width: int
    height: int

    @property
    def tokens(self) -> int:
        """Anthropic's published formula. An estimate, for servers that do not report what they used."""
        return -(-self.width // 28) * -(-self.height // 28)


def prepare_image(data: bytes, label: str) -> LLMImage | None:
    """Scaled and encoded again. None when it is not a picture that can be read."""
    from PIL import Image

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as opened:
                im = opened.convert("RGB")
        im.thumbnail((MAX_IMAGE_EDGE, MAX_IMAGE_EDGE))
        for kind, options in (("PNG", {"optimize": True}), ("JPEG", {"quality": 85}), ("JPEG", {"quality": 60})):
            out = io.BytesIO()
            im.save(out, kind, **options)
            if out.tell() <= MAX_IMAGE_BYTES:
                return LLMImage(out.getvalue(), f"image/{kind.lower()}", label, im.width, im.height)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        pass
    return None


class LLMProvider(Protocol):
    name: str

    def complete(self, *, model_class: str, system: str, user: str, schema: dict[str, Any],
                 max_output_tokens: int, timeout: float, images: Sequence[LLMImage] = ()) -> LLMReply: ...

    def accepts_images(self, model_class: str) -> bool:
        """False when the model cannot read pictures and also when nobody can say."""
        ...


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
        return AnthropicProvider(s.llm_api_key.get_secret_value() or None, s.llm_base_url, main, s.llm_model_small or main,
                                 vision=s.llm_vision)
    if kind in ("openai_compatible", "ollama"):
        from .openai_compatible import OpenAICompatibleProvider

        base = s.llm_base_url or ("http://127.0.0.1:11434/v1" if kind == "ollama" else "")
        if not base or not s.llm_model_reasoning:
            raise RuntimeError(f"{kind} needs OMNIQA_LLM_MODEL_REASONING" + ("" if base else " and OMNIQA_LLM_BASE_URL"))
        return OpenAICompatibleProvider(kind, base, s.llm_api_key.get_secret_value(), s.llm_model_reasoning,
                                        s.llm_model_small or s.llm_model_reasoning, vision=s.llm_vision)
    raise RuntimeError(f"Unknown OMNIQA_LLM_PROVIDER {kind!r}")
