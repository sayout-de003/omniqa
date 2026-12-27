"""Per-organisation encryption. Each organisation's key derives from the master key with HKDF, and the
organisation and purpose are bound as associated data. Replace `_org_key` with a KMS call to support
customer-managed keys."""

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import get_settings


def _org_key(organization_id: str) -> bytes:
    raw = get_settings().master_key.get_secret_value()
    if not raw:
        raise RuntimeError("OMNIQA_MASTER_KEY is not set")
    return HKDF(hashes.SHA256(), 32, None, b"omniqa/org/" + organization_id.encode()).derive(raw.encode())


def encrypt(organization_id: str, purpose: str, plaintext: str) -> str:
    nonce = os.urandom(12)
    aad = f"{organization_id}|{purpose}".encode()
    sealed = AESGCM(_org_key(organization_id)).encrypt(nonce, plaintext.encode(), aad)
    return "v1:" + base64.b64encode(nonce + sealed).decode()


def decrypt(organization_id: str, purpose: str, ciphertext: str) -> str:
    if not ciphertext.startswith("v1:"):
        raise ValueError("unknown ciphertext version")
    raw = base64.b64decode(ciphertext[3:])
    aad = f"{organization_id}|{purpose}".encode()
    return AESGCM(_org_key(organization_id)).decrypt(raw[:12], raw[12:], aad).decode()


def new_token(prefix: str) -> tuple[str, str]:
    """(token shown once, hash to store)"""
    t = f"{prefix}_{secrets.token_urlsafe(32)}"
    return t, hash_token(t)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
