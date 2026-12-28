"""Which model gets a task, and whether it was asked the same before."""

import hashlib
import json
from collections.abc import Collection
from dataclasses import replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db.models import AuditEvent
from . import runner
from .contracts import AgentContract


def tier(contract: AgentContract, *, hard: bool) -> AgentContract:
    """Contradictions and high risk need the reasoning model. The small one is enough to vary what is known."""
    return replace(contract, model_class="reasoning" if hard else "small")


def content_hash(contract: AgentContract, context: dict[str, Any]) -> str:
    text = json.dumps([contract.name, contract.model_class, contract.system, context], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def answered(db: Session, contract: AgentContract, *, organization_id: str, project_id: str, content: str) -> bool:
    return db.scalar(select(AuditEvent.id).where(
        AuditEvent.organization_id == organization_id, AuditEvent.target_id == project_id, AuditEvent.action == "agent.call",
        AuditEvent.actor_id == f"agent:{contract.name}"[:40], AuditEvent.data["content_hash"].astext == content,
        AuditEvent.data["ok"].astext == "true").limit(1)) is not None


def ask_once(db: Session, contract: AgentContract, context: dict[str, Any], *, organization_id: str, project_id: str,
             run_id: str | None = None, unhashed: Collection[str] = ()) -> Any | None:
    """Like run_agent, but None as well when the same content had a usable answer before. The caller has stored what came of
    it. `unhashed`: parts of the context that change because of the answer itself, such as the list of existing titles."""
    content = content_hash(contract, {k: v for k, v in context.items() if k not in unhashed})
    if answered(db, contract, organization_id=organization_id, project_id=project_id, content=content):
        return None
    return runner.run_agent(db, contract, context, organization_id=organization_id, project_id=project_id, run_id=run_id, content_hash=content)
