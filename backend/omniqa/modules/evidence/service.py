"""Evidence is immutable. Bytes live in object storage under the organisation's prefix; rows hold the metadata."""

import hashlib
import io
import re
from datetime import timedelta
from typing import Any

import structlog
from omniqa_contracts.protocol import EvidenceMeta, EvidenceReceipt
from sqlalchemy import select
from sqlalchemy.orm import Session

from ...core.errors import AppError, Conflict, Invalid, NotFound
from ...core.ids import new_id
from ...core.storage import get_storage
from ...core.tenancy import system_session, tenant_session
from ...db import models as m
from ..jobs.tokens import ExecutionClaims

log = structlog.get_logger()
MAX_BYTES = 200 * 1024 * 1024
MASK = "[REDACTED]"
_MIME = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+-]+$")
_IMAGES = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


class TooLarge(AppError):
    status, code = 413, "too_large"


class IntegrityError(AppError):
    status, code = 500, "evidence_integrity"


def store(db: Session, *, project_id: str, run_id: str | None, type: str, data: bytes, mime_type: str, label: str = "",
          scenario_execution_id: str | None = None, extra: dict[str, Any] | None = None, job_id: str | None = None,
          application_version: str | None = None, environment_id: str | None = None, redaction_status: str = "original",
          derived_from_id: str | None = None) -> m.EvidenceAsset:
    if len(data) > MAX_BYTES:
        raise TooLarge("Evidence files can be at most 200 MB.")
    mime_type = mime_type.split(";")[0].strip().lower()
    if not _MIME.match(mime_type):
        raise Invalid("Invalid MIME type")
    project = db.get(m.Project, project_id)
    if project is None:
        raise NotFound("Project not found")
    org = db.get(m.Organization, project.organization_id)
    run = db.get(m.TestRun, run_id) if run_id else None
    id_ = new_id("ev")
    row = m.EvidenceAsset(
        id=id_, organization_id=project.organization_id, project_id=project_id, run_id=run_id, job_id=job_id,
        scenario_execution_id=scenario_execution_id, type=type, label=label[:300],
        storage_key=f"{project.organization_id}/{project_id}/{run_id or 'no-run'}/{id_}",
        sha256=hashlib.sha256(data).hexdigest(), mime_type=mime_type[:100], size=len(data), data=extra or {},
        application_version=application_version or (run.application_version if run else None),
        environment_id=environment_id or (run.environment_id if run else None),
        redaction_status=redaction_status, derived_from_id=derived_from_id,
        expires_at=m.now() + timedelta(days=org.retention_days),
    )
    get_storage().put(row.storage_key, data, row.mime_type)
    db.add(row)
    db.flush()
    return row


def upload(c: ExecutionClaims, meta: EvidenceMeta, data: bytes) -> EvidenceReceipt:
    """Accepted while the lease is current, also after a cancellation, so partial evidence is kept."""
    if len(data) > MAX_BYTES:
        raise TooLarge("Evidence files can be at most 200 MB.")
    digest = hashlib.sha256(data).hexdigest()
    if digest != meta.sha256.lower():
        raise Invalid("The file does not match its SHA-256. Upload it again.", code="checksum_mismatch")
    from ..usage.service import record_usage

    with tenant_session(c.org_id) as db:
        job = db.scalar(select(m.TestJob).where(m.TestJob.id == c.job_id, m.TestJob.organization_id == c.org_id))
        if job is None or job.lease_id != c.lease_id:
            raise Conflict("This lease is no longer valid. Stop the job.", code="lease_lost")
        meta.scenario_execution_id = meta.scenario_execution_id or None  # a job outside a run has none
        if meta.scenario_execution_id:
            ex = db.get(m.ScenarioExecution, meta.scenario_execution_id)
            if ex is None or ex.job_id != job.id:
                raise NotFound("Scenario execution not found")
        row = db.scalar(select(m.EvidenceAsset).where(  # the same file sent again after a lost reply
            m.EvidenceAsset.job_id == job.id, m.EvidenceAsset.sha256 == digest, m.EvidenceAsset.type == meta.type,
            m.EvidenceAsset.label == meta.label[:300],
            m.EvidenceAsset.scenario_execution_id.is_not_distinct_from(meta.scenario_execution_id)))
        if row is None:
            row = store(db, project_id=job.project_id, run_id=job.run_id, type=meta.type, data=data,
                        mime_type=meta.mime_type, label=meta.label, scenario_execution_id=meta.scenario_execution_id,
                        extra=meta.data, job_id=job.id, environment_id=job.environment_id,
                        application_version=job.payload.get("application_version"))
            record_usage(db, organization_id=c.org_id, project_id=job.project_id, run_id=job.run_id,
                         meter="evidence_bytes", quantity=len(data), idempotency_key=f"evidence:{row.id}")
        return EvidenceReceipt(evidence_id=row.id, sha256=row.sha256, size=row.size)


def _read(row: m.EvidenceAsset) -> bytes:
    data = get_storage().get(row.storage_key)
    if hashlib.sha256(data).hexdigest() != row.sha256:
        log.error("evidence_integrity_failure", evidence_id=row.id)
        raise IntegrityError("This evidence file no longer matches its recorded checksum.")
    return data


def read_bytes(db: Session, evidence_id: str) -> bytes:
    row = db.get(m.EvidenceAsset, evidence_id)
    if row is None:
        raise NotFound("Evidence not found")
    return _read(row)


def read_for_job(c: ExecutionClaims, evidence_id: str) -> bytes:
    with tenant_session(c.org_id) as db:
        row = db.scalar(select(m.EvidenceAsset).where(m.EvidenceAsset.id == evidence_id,
                                                     m.EvidenceAsset.project_id == c.project_id))
        if row is None:
            raise NotFound("Evidence not found")
        return _read(row)


def redact(db: Session, row: m.EvidenceAsset, *, texts: list[str], regions: list[tuple[int, int, int, int]]) -> m.EvidenceAsset:
    """Create a derived asset. The original stays, so the audit trail does too."""
    data = _read(row)
    if row.mime_type in _IMAGES:
        if not regions:
            raise Invalid("Choose at least one region to cover.")
        from PIL import Image, ImageDraw

        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            draw = ImageDraw.Draw(im)
            for x, y, w, h in regions:
                draw.rectangle((x, y, x + w, y + h), fill="black")
            out = io.BytesIO()
            im.save(out, _IMAGES[row.mime_type])
        redacted = out.getvalue()
    elif row.mime_type.startswith("text/") or row.mime_type.endswith(("json", "xml", "x-diff", "x-patch")):
        if not texts:
            raise Invalid("Enter at least one text to remove.")
        text = data.decode("utf-8", "replace")
        for t in sorted(texts, key=len, reverse=True):
            text = text.replace(t, MASK)
        redacted = text.encode()
        if redacted == data:
            raise Invalid("None of these texts appear in the file.")
    else:
        raise Invalid("Only images and text files can be redacted.")
    return store(db, project_id=row.project_id, run_id=row.run_id, type=row.type, data=redacted, mime_type=row.mime_type,
                 label=row.label, scenario_execution_id=row.scenario_execution_id, extra=dict(row.data), job_id=row.job_id,
                 application_version=row.application_version, environment_id=row.environment_id,
                 redaction_status="redacted", derived_from_id=row.id)


def purge_expired(limit: int = 500) -> int:
    """Delete evidence past its retention. Approved visual baselines and mobile builds are kept while in use."""
    in_use = select(m.VisualBaseline.evidence_id)
    with system_session() as db:
        due = db.execute(select(m.EvidenceAsset.organization_id, m.EvidenceAsset.id).where(
            m.EvidenceAsset.expires_at < m.now(), m.EvidenceAsset.id.not_in(in_use),
            m.EvidenceAsset.id.not_in(select(m.MobileBuild.evidence_id))).limit(limit)).all()
    for org_id, id_ in due:
        with tenant_session(org_id) as db:
            row = db.get(m.EvidenceAsset, id_)
            if row:
                get_storage().delete(row.storage_key)
                db.delete(row)
    return len(due)


