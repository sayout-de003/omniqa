"""Runs a bounded agent: checks the budget, redacts secrets, calls the model, validates, meters and audits."""

import json
import re
from collections.abc import Sequence
from typing import Any, TypeVar

import structlog
from omniqa_contracts import tracing
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from ..adapters.llm import LLMError, LLMImage, get_provider
from ..core.errors import LimitExceeded
from ..core.ids import new_id
from ..db.models import AuditEvent
from .contracts import AgentContract

log = structlog.get_logger()
T = TypeVar("T", bound=BaseModel)

_SECRETS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S), "[redacted key]"),
    (re.compile(r"\b(?:sk|pk|rk|ghp|gho|ghs|github_pat|xox[abprs]|AKIA|oq)[-_A-Za-z0-9]{16,}"), "[redacted token]"),
    (re.compile(r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}"), "[redacted token]"),
    (re.compile(r"(?i)((?:password|passwd|secret|api_?key|access_?token|authorization)\\?[\"']?\s*[:=]\s*\\?[\"'])[^\"'\n\\]{4,}"),
     r"\1[redacted]"),
    (re.compile(r"(\w+://[^\s:/@]+:)[^\s@/]+@"), r"\1[redacted]@"),
]


def redact(text: str) -> str:
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def available() -> bool:
    return get_provider() is not None


def can_read_images(contract: AgentContract) -> bool:
    check = getattr(get_provider(), "accepts_images", None)
    return contract.max_images > 0 and check is not None and check(contract.model_class)


def run_agent(db: Session, contract: AgentContract, context: dict[str, Any], *, organization_id: str,
              project_id: str, run_id: str | None = None,
              images: Sequence[LLMImage] = (), content_hash: str = "") -> Any | None:
    """The validated output, or None when no model is configured, the budget is spent or no reply was usable.
    Callers must then use their deterministic path."""
    provider = get_provider()
    if provider is None:
        return None
    unknown = set(context) - set(contract.context)
    if unknown:
        raise ValueError(f"{contract.name} may not receive {sorted(unknown)}")

    if len(images) > contract.max_images:
        raise ValueError(f"{contract.name} may receive {contract.max_images} images, not {len(images)}")
    if images and not can_read_images(contract):
        log.info("agent_without_vision", agent=contract.name, project_id=project_id)
        return None

    from ..modules.usage.service import record_usage, remaining_budget

    budget = remaining_budget(db, organization_id=organization_id, project_id=project_id)
    if any((left := budget.get(m)) is not None and left <= 0 for m in ("llm_input_tokens", "llm_output_tokens")):
        log.info("agent_budget_spent", agent=contract.name, project_id=project_id)
        return None

    # A closing tag inside the data must not end the data block. \u003c is still valid JSON for "<".
    data = redact(json.dumps(context, ensure_ascii=False, default=str)).replace("</data", "\\u003c/data")
    if len(data) > contract.max_input_chars:
        raise LimitExceeded(f"Too much context for the {contract.name} agent", code="context_too_large")

    result, error, tokens_in, tokens_out, model = None, "", 0, 0, ""
    for _ in range(contract.max_attempts):
        try:
            with tracing.span("llm.request", omniqa_purpose=contract.name):
                reply = provider.complete(
                    model_class=contract.model_class, system=contract.system, user=f"<data>\n{data}\n</data>",
                    schema=contract.output.model_json_schema(), max_output_tokens=contract.max_output_tokens,
                    timeout=contract.timeout_seconds,
                    **({"images": list(images)} if images else {}),
                )
        except LLMError as e:
            tokens_in, tokens_out, error = tokens_in + e.input_tokens, tokens_out + e.output_tokens, str(e)
            if e.retryable:
                continue
            break
        # Some servers report no usage. Pictures are the large part then, so at least they are counted.
        used_in = reply.input_tokens or sum(i.tokens for i in images)
        tokens_in, tokens_out, model = tokens_in + used_in, tokens_out + reply.output_tokens, reply.model
        try:
            result, error = contract.output.model_validate_json(reply.text), ""
            break
        except ValidationError as e:
            error = f"The reply did not match the schema ({e.error_count()} errors)"

    call_id = new_id("llm")
    for meter, quantity in (("llm_input_tokens", tokens_in), ("llm_output_tokens", tokens_out)):
        if quantity:
            record_usage(db, organization_id=organization_id, project_id=project_id, run_id=run_id, meter=meter,
                         quantity=quantity, idempotency_key=f"{call_id}:{meter}")
    db.add(AuditEvent(
        organization_id=organization_id, actor_type="system", actor_id=f"agent:{contract.name}"[:40],
        action="agent.call", target_type="project", target_id=project_id,
        data={"provider": provider.name, "model": model, "ok": result is not None, "error": error, "run_id": run_id,
              "input_tokens": tokens_in, "output_tokens": tokens_out, "images": len(images),
              "content_hash": content_hash},
    ))
    if result is None:
        log.warning("agent_failed", agent=contract.name, error=error)
    return result
