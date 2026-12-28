"""Customer-managed keys (AWS KMS), used by core/crypto.py.

The customer's KMS key wraps one random data key per organisation. KMS returns it only with the encryption context
{"omniqa:organization": <id>}, so the customer's key policy can insist that OmniQA uses the key for that organisation
and no other. Unwrapped keys stay in memory for a few minutes: after the customer disables the key, OmniQA loses
access within that time.
"""

import base64
import re
import time

import structlog
from botocore.exceptions import BotoCoreError, ClientError
from sqlalchemy import select

from ..db.models import OrganizationKey
from .errors import Unavailable
from .tenancy import tenant_session

log = structlog.get_logger()
CACHE_SECONDS = 300
ARN = re.compile(r"arn:aws(?:-cn|-us-gov)?:kms:([a-z]{2}(?:-[a-z]+)+-\d):\d{12}:key/[A-Za-z0-9-]{1,128}")
_cache: dict[str, tuple[float, bytes]] = {}


def kms_client(arn: str):
    import boto3
    from botocore.config import Config

    return boto3.client("kms", region_name=ARN.fullmatch(arn)[1],
                        config=Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 2}))


def _context(org_id: str) -> dict[str, str]:
    return {"omniqa:organization": org_id}


def _unavailable(e: Exception) -> Unavailable:
    code = e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__
    log.warning("customer_key_unavailable", error=code)
    return Unavailable("Your organization's encryption key cannot be used right now. Check the key and its policy in AWS KMS.",
                       code="customer_key_unavailable", details={"reason": code})


def wrap_new_key(org_id: str, arn: str) -> str:
    """A new data key, wrapped. Also proves that OmniQA can decrypt with it before anything depends on it."""
    client = kms_client(arn)
    try:
        r = client.generate_data_key(KeyId=arn, KeySpec="AES_256", EncryptionContext=_context(org_id))
        back = client.decrypt(CiphertextBlob=r["CiphertextBlob"], KeyId=arn, EncryptionContext=_context(org_id))
    except (ClientError, BotoCoreError) as e:
        raise _unavailable(e) from None
    if back["Plaintext"] != r["Plaintext"]:
        raise Unavailable("AWS KMS returned a different key than it created.", code="customer_key_unavailable")
    return base64.b64encode(r["CiphertextBlob"]).decode()


def _unwrap(row: OrganizationKey) -> bytes:
    hit = _cache.get(row.id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        r = kms_client(row.key_ref).decrypt(CiphertextBlob=base64.b64decode(row.wrapped_key), KeyId=row.key_ref,
                                            EncryptionContext=_context(row.organization_id))
    except (ClientError, BotoCoreError) as e:
        _cache.pop(row.id, None)
        raise _unavailable(e) from None
    _cache[row.id] = (time.monotonic() + CACHE_SECONDS, r["Plaintext"])
    return r["Plaintext"]


def active_key(org_id: str) -> tuple[str, bytes] | None:
    with tenant_session(org_id) as db:
        row = db.scalar(select(OrganizationKey).where(OrganizationKey.organization_id == org_id, OrganizationKey.active))
    return (row.id, _unwrap(row)) if row else None


def key_by_id(org_id: str, key_id: str) -> bytes:
    with tenant_session(org_id) as db:
        row = db.scalar(select(OrganizationKey).where(OrganizationKey.organization_id == org_id,
                                                      OrganizationKey.id == key_id))
    if row is None:
        raise ValueError("unknown encryption key")
    return _unwrap(row)
