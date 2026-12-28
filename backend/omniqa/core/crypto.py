"""Per-organisation encryption. Each organisation's key derives from the master key with HKDF, or is a data key that
the customer's own KMS key protects (core/customer_keys.py). The organisation and purpose are bound as associated data.

Ciphertext starts with the key it needs:
    v1:<data>            master key version 1 (written before keys had versions)
    v2:<version>:<data>  that version of the master key
    v3:<key id>:<data>   an organization_keys row
Everything stored with `encrypt` has to be listed in core/rotation.py, or key rotation would miss it.
"""

import base64
import hashlib
import hmac
import os
import secrets

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import get_settings


def _org_key(organization_id: str, version: int) -> bytes:
    s = get_settings()
    raw = s.master_key.get_secret_value() if version == s.master_key_version else s.previous_keys().get(version)
    if not raw:
        raise RuntimeError("OMNIQA_MASTER_KEY is not set" if version == s.master_key_version else
                           f"master key version {version} is not configured")
    return HKDF(hashes.SHA256(), 32, None, b"omniqa/org/" + organization_id.encode()).derive(raw.encode())


def _current(organization_id: str) -> tuple[str, bytes]:
    """(ciphertext prefix, key) for new data."""
    s = get_settings()
    if s.customer_keys != "none":
        from .customer_keys import active_key

        if own := active_key(organization_id):
            return f"v3:{own[0]}:", own[1]
    return f"v2:{s.master_key_version}:", _org_key(organization_id, s.master_key_version)


def current_prefix(organization_id: str) -> str:
    return _current(organization_id)[0]


def encrypt(organization_id: str, purpose: str, plaintext: str) -> str:
    prefix, key = _current(organization_id)
    nonce = os.urandom(12)
    sealed = AESGCM(key).encrypt(nonce, plaintext.encode(), f"{organization_id}|{purpose}".encode())
    return prefix + base64.b64encode(nonce + sealed).decode()


def decrypt(organization_id: str, purpose: str, ciphertext: str) -> str:
    version, _, rest = ciphertext.partition(":")
    key_id, _, data = rest.rpartition(":")
    if version == "v1" and not key_id:
        key = _org_key(organization_id, 1)
    elif version == "v2" and key_id.isdigit():
        key = _org_key(organization_id, int(key_id))
    elif version == "v3" and key_id:
        from .customer_keys import key_by_id

        key = key_by_id(organization_id, key_id)
    else:
        raise ValueError("unknown ciphertext version")
    raw = base64.b64decode(data)
    return AESGCM(key).decrypt(raw[:12], raw[12:], f"{organization_id}|{purpose}".encode()).decode()


def new_token(prefix: str) -> tuple[str, str]:
    """(token shown once, hash to store)"""
    t = f"{prefix}_{secrets.token_urlsafe(32)}"
    return t, hash_token(t)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
