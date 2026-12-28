"""Keys, client addresses, organisation policies, TOTP and SCIM input. No database."""

import base64
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import omniqa
import pyotp
import pytest
from omniqa.core import client_ip, crypto, customer_keys, rotation
from omniqa.core.config import Settings, get_settings
from omniqa.core.errors import AppError, Forbidden, Unauthenticated, Unavailable
from omniqa.core.policies import Policies, access_problem, enforce
from omniqa.modules.mfa.service import matching_step
from omniqa.modules.scim import service as scim
from omniqa.modules.sso.service import normalize_domain, safe_path
from pydantic import SecretStr, ValidationError


# ---------------------------------------------------------------- keys
def rotate(monkeypatch, version: int, key: str, previous: str = "") -> None:
    s = get_settings()
    monkeypatch.setattr(s, "master_key", SecretStr(key))
    monkeypatch.setattr(s, "master_key_version", version)
    monkeypatch.setattr(s, "master_keys_previous", SecretStr(previous))


def test_values_stay_readable_across_a_rotation(monkeypatch):
    rotate(monkeypatch, 1, "a" * 40)
    old = crypto.encrypt("org_1", "p:1", "secret")
    legacy = "v1:" + old.rpartition(":")[2]
    rotate(monkeypatch, 2, "b" * 40, '{"1": "' + "a" * 40 + '"}')
    assert old.startswith("v2:1:") and [crypto.decrypt("org_1", "p:1", x) for x in (old, legacy)] == ["secret"] * 2
    assert crypto.encrypt("org_1", "p:1", "x").startswith("v2:2:") and crypto.current_prefix("org_1") == "v2:2:"
    rotate(monkeypatch, 2, "b" * 40)
    with pytest.raises(RuntimeError):
        crypto.decrypt("org_1", "p:1", old)


def test_ciphertext_is_bound_to_organization_and_purpose():
    value = crypto.encrypt("org_1", "p:1", "secret")
    for org, purpose in (("org_2", "p:1"), ("org_1", "p:2")):
        with pytest.raises(Exception):  # noqa: B017 - InvalidTag
            crypto.decrypt(org, purpose, value)
    for bad in ("v9:1:AAAA", "AAAA", "v2:x:AAAA"):
        with pytest.raises(ValueError):
            crypto.decrypt("org_1", "p:1", bad)


def test_rotation_knows_every_encrypted_value():
    """A purpose that is missing in STORED would become unreadable once the old key is thrown away."""
    root = Path(omniqa.__file__).parent
    used = set()
    for p in root.rglob("*.py"):
        used |= set(re.findall(r'(?<!def )\bencrypt\([^"\']*?f["\']([a-z_]+):', p.read_text()))
    assert used == {s.purpose for s in rotation.STORED}


def test_settings_that_would_fail_open_are_refused():
    for bad in ({"payment_provider": "stripe"}, {"payment_provider": "paypal"}, {"trusted_proxies": "nonsense"},
                {"master_keys_previous": SecretStr('{"1": "x"}')}, {"customer_keys": "gcp"},
                {"dedicated_worker_keys": SecretStr('{"org_1": "short"}')}):
        with pytest.raises((RuntimeError, ValueError)):
            Settings(_env_file=None, **bad).check()


def test_customer_key_uses_the_organization_as_context(monkeypatch):
    import boto3
    from botocore.stub import Stubber

    arn = "arn:aws:kms:ap-south-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"
    client = boto3.client("kms", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="x")
    monkeypatch.setattr(customer_keys, "kms_client", lambda _arn: client)
    context = {"omniqa:organization": "org_1"}
    with Stubber(client) as stub:
        stub.add_response("generate_data_key", {"CiphertextBlob": b"wrapped", "Plaintext": b"k" * 32, "KeyId": arn},
                          {"KeyId": arn, "KeySpec": "AES_256", "EncryptionContext": context})
        stub.add_response("decrypt", {"Plaintext": b"k" * 32, "KeyId": arn},
                          {"CiphertextBlob": b"wrapped", "KeyId": arn, "EncryptionContext": context})
        assert customer_keys.wrap_new_key("org_1", arn) == base64.b64encode(b"wrapped").decode()
        row = SimpleNamespace(id="okey_1", key_ref=arn, wrapped_key="d3JhcHBlZA==", organization_id="org_1")
        stub.add_client_error("decrypt", "DisabledException")
        with pytest.raises(Unavailable) as e:
            customer_keys._unwrap(row)
        assert e.value.code == "customer_key_unavailable" and "okey_1" not in customer_keys._cache
    assert not customer_keys.ARN.fullmatch("arn:aws:kms:ap-south-1:111122223333:alias/x")


# ---------------------------------------------------------------- client address
@pytest.mark.parametrize("peer,header,expected", [
    ("203.0.113.5", "198.51.100.1", "203.0.113.5"),  # not our proxy: the header is ignored
    ("10.0.0.2", "198.51.100.1", "198.51.100.1"),
    ("10.0.0.2", "6.6.6.6, 198.51.100.1", "198.51.100.1"),  # the client wrote the first part
    ("10.0.0.2", "6.6.6.6, 198.51.100.1, 10.0.0.9", "198.51.100.1"),
    ("10.0.0.2", "198.51.100.1, junk", "10.0.0.2"),
    ("10.0.0.2", "", "10.0.0.2"),
    ("::ffff:203.0.113.5", "", "203.0.113.5"),
])
def test_only_our_proxies_name_the_client(peer, header, expected):
    assert client_ip.resolve(peer, header, client_ip._networks("10.0.0.0/8")) == expected


# ---------------------------------------------------------------- policies
def test_ip_rules():
    p = Policies(ip_allowlist=["203.0.113.7/24", "2001:db8::/32", "::ffff:198.51.100.0/120"])
    assert p.ip_allowlist == ["203.0.113.0/24", "2001:db8::/32", "198.51.100.0/24"]
    assert all(p.allows_ip(x) for x in ("203.0.113.200", "2001:db8::1", "::ffff:203.0.113.1", "198.51.100.9"))
    assert not any(p.allows_ip(x) for x in ("203.0.114.1", "2001:db9::1", "", "unknown"))
    with pytest.raises(ValidationError):
        Policies(ip_allowlist=["not an ip"])


def test_who_may_enter():
    def who(**kw):
        return SimpleNamespace(**{"kind": "user", "method": "password", "mfa_at": None, "signed_in_at": datetime.now(UTC)} | kw)

    both = Policies(sso_required=True, mfa_required=True)
    assert access_problem(both, who(), "owner") == "sso_required"
    assert access_problem(both, who(mfa_at=1), "admin") == "sso_required"
    assert access_problem(both, who(mfa_at=1), "owner") is None  # the way back in when the provider is broken
    assert access_problem(both, who(method="sso"), "viewer") is None
    assert access_problem(Policies(mfa_required=True), who(), "viewer") == "mfa_required"
    with pytest.raises(Unauthenticated):
        enforce(Policies(session_hours=1), who(signed_in_at=datetime.now(UTC) - timedelta(hours=2)), "owner", "1.1.1.1")
    with pytest.raises(Forbidden):
        enforce(Policies(ip_allowlist=["10.0.0.0/8"]), who(kind="api_key"), "owner", "1.1.1.1")


# ---------------------------------------------------------------- TOTP
def test_a_totp_code_counts_once_and_only_near_its_time():
    secret, t = pyotp.random_base32(), 1_800_000_000
    code = pyotp.TOTP(secret).at(t)
    step = matching_step(secret, code, None, t)
    assert step == t // 30
    assert matching_step(secret, code, step, t) is None  # replay
    assert matching_step(secret, code, None, t + 30) == step
    assert matching_step(secret, code, None, t + 90) is None


# ---------------------------------------------------------------- SSO and SCIM input
def test_redirects_stay_on_the_dashboard():
    assert safe_path("/projects/1?tab=a") == "/projects/1?tab=a"
    for bad in ("//evil.example", "/\\evil.example", "https://evil.example", "", "x", "/a\nb", "/a#b"):
        assert safe_path(bad) == "/"


def test_domains():
    assert normalize_domain(" Corp.Example. ") == "corp.example"
    for bad in ("corp", "a@b.example", "1.2.3.4", "-a.example", "a..example", "*.example.com", ""):
        with pytest.raises(AppError):
            normalize_domain(bad)


def test_scim_input_as_providers_send_it():
    assert scim._bool("False") is False and scim._bool(True) is True
    assert scim.parse_filter('userName Eq "A\\"b"', ("userName",)) == ("userName", 'A"b')
    assert scim.parse_filter(f'{scim.USER_SCHEMA}:userName eq "x"', ("userName",)) == ("userName", "x")
    assert scim.operations({"Operations": [{"op": "Replace", "value": {"active": False}}]}) == [("replace", "", {"active": False})]
    assert scim._email({"userName": "ana", "emails": [{"value": "x@a.example"}, {"value": "Ana@A.example", "primary": True}]}) \
        == "ana@a.example"
    for call in (lambda: scim.parse_filter('userName co "x"', ("userName",)), lambda: scim._bool("maybe"),
                 lambda: scim.parse_filter('userName eq "a" or active eq "true"', ("userName",)),
                 lambda: scim.operations({"Operations": [{"op": "move"}]}), lambda: scim.operations({}),
                 lambda: scim._email({"userName": "ana"}), lambda: scim._member_ids([{"value": 1}])):
        with pytest.raises(scim.ScimError):
            call()
