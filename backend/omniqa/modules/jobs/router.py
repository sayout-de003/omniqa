"""Worker protocol. See omniqa_contracts.protocol."""

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from omniqa_contracts.protocol import (
    EvidenceMeta,
    EvidenceReceipt,
    HeartbeatReply,
    JobEvent,
    JobResult,
    LeasedJob,
    LeaseRequest,
    LiveFrame,
    LiveReply,
)
from pydantic import ValidationError

from ...core.errors import Forbidden, Invalid, Unauthenticated
from ..evidence import service as evidence
from . import service
from .tokens import ExecutionClaims, verify

internal_router = APIRouter()


def _bearer(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise Unauthenticated("Missing worker token")
    return token.strip()


def worker(request: Request) -> service.WorkerIdentity:
    return service.authenticate_worker(_bearer(request))


def execution(request: Request) -> ExecutionClaims:
    claims = verify(_bearer(request))
    if claims.job_id != request.path_params["job_id"]:
        raise Forbidden("The token is for another job")
    return claims


Execution = Annotated[ExecutionClaims, Depends(execution)]


@internal_router.post("/jobs/lease", response_model=LeasedJob)
def lease(req: LeaseRequest, who: Annotated[service.WorkerIdentity, Depends(worker)]):
    leased = service.lease(who, req)
    return leased if leased else Response(status_code=204)


@internal_router.post("/jobs/{job_id}/heartbeat")
def heartbeat(job_id: str, c: Execution) -> HeartbeatReply:
    return service.heartbeat(c)


@internal_router.post("/jobs/{job_id}/events", status_code=204)
def events(job_id: str, c: Execution, events: list[JobEvent]) -> None:
    service.record_events(c, events)


@internal_router.post("/jobs/{job_id}/live")
def live(job_id: str, c: Execution, frame: LiveFrame) -> LiveReply:
    return service.live_exchange(c, frame)


@internal_router.post("/jobs/{job_id}/evidence")
def upload(job_id: str, c: Execution, file: Annotated[UploadFile, File()], meta: Annotated[str, Form()]) -> EvidenceReceipt:
    try:
        parsed = EvidenceMeta.model_validate_json(meta)
    except ValidationError:
        raise Invalid("meta is not valid EvidenceMeta") from None
    data = file.file.read(evidence.MAX_BYTES + 1)
    return evidence.upload(c, parsed, data)


@internal_router.get("/jobs/{job_id}/evidence/{evidence_id}")
def download(job_id: str, evidence_id: str, c: Execution) -> Response:
    data = evidence.read_for_job(c, evidence_id)
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


@internal_router.post("/jobs/{job_id}/complete")
def complete(job_id: str, c: Execution, result: JobResult) -> dict[str, str]:
    return {"status": service.complete(c, result)}
