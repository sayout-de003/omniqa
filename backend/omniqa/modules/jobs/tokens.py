"""Execution tokens: a JWT that is good for one job and one lease."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from ...core.config import get_settings
from ...core.errors import Unauthenticated

AUDIENCE = "omniqa-execution"
GRACE = timedelta(minutes=5)


@dataclass(frozen=True)
class ExecutionClaims:
    org_id: str
    project_id: str
    run_id: str | None
    job_id: str
    lease_id: str
    deadline: datetime  # when the job's time budget ends


def _key() -> str:
    k = get_settings().token_signing_key.get_secret_value()
    if not k:
        raise RuntimeError("OMNIQA_TOKEN_SIGNING_KEY is not set")
    return k


def issue(*, org_id: str, project_id: str, run_id: str | None, job_id: str, lease_id: str, timeout_seconds: int) -> str:
    now = datetime.now(UTC)
    deadline = now + timedelta(seconds=timeout_seconds)
    return jwt.encode({
        "aud": AUDIENCE, "sub": job_id, "org": org_id, "prj": project_id, "run": run_id, "lease": lease_id,
        "iat": now, "exp": deadline + GRACE, "deadline": int(deadline.timestamp()),
    }, _key(), algorithm="HS256")


def verify(token: str) -> ExecutionClaims:
    try:
        c = jwt.decode(token, _key(), algorithms=["HS256"], audience=AUDIENCE,
                       options={"require": ["exp", "sub", "org", "lease"]})
    except jwt.InvalidTokenError as e:
        raise Unauthenticated("Invalid execution token") from e
    return ExecutionClaims(c["org"], c["prj"], c["run"], c["sub"], c["lease"], datetime.fromtimestamp(c["deadline"], UTC))
