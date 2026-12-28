"""SAML responses that must be refused, and the one that must not. Signatures need the xmlsec1 program (CI has it)."""

import os
import shutil

import pytest
from omniqa.core.errors import Invalid
from omniqa.modules.sso import saml
from omniqa.modules.sso.errors import SsoError
from saml_idp import RSA_SHA256, assertion, encode, key_and_cert, response, sign, signature

signed = pytest.mark.skipif(not shutil.which("xmlsec1") and not os.environ.get("CI"), reason="needs xmlsec1")
ISSUER = "https://idp.example/saml"
SP = saml.Sp("https://qa.example/api/v1/auth/sso/saml/sso_1", "https://qa.example/api/v1/auth/sso/saml/sso_1/acs")
REQUEST = "id-request-1"


def idp(name="idp") -> saml.IdP:
    return saml.IdP(ISSUER, "https://idp.example/sso", (key_and_cert(name)[1],))


def make(**kw) -> str:
    fields = {"issuer": ISSUER, "audience": SP.entity_id, "acs": SP.acs_url, "request_id": REQUEST} | kw
    return response(assertion(**fields), issuer=ISSUER, acs=SP.acs_url, request_id=REQUEST)


def read(xml: str, name="idp"):
    return saml.read_response(SP, idp(name), encode(xml), REQUEST)


@signed
def test_a_correct_response_is_accepted():
    out = read(sign(make(), key_and_cert()[0]))
    assert (out["subject"], out["email"]) == ("subject-1", "ana@corp.example") and out["authenticated_at"]


@signed
@pytest.mark.parametrize("change", [
    {"audience": "https://qa.example/api/v1/auth/sso/saml/sso_2"},  # an assertion for another connection
    {"audience": None}, {"ends": -5}, {"starts": 10}, {"request_id": None}, {"request_id": "id-other"},
    {"recipient": "https://evil.example/acs"}, {"recipient": SP.entity_id}, {"issuer": "https://other.example"},
    {"name_format": "transient"}, {"subject": ""},
], ids=lambda c: next(f"{k}={v}" for k, v in c.items()))
def test_a_correctly_signed_response_with_wrong_content_is_refused(change):
    with pytest.raises(SsoError) as e:
        read(sign(make(**change), key_and_cert()[0]))
    assert "SignatureError" not in e.value.message  # refused for its content


@signed
def test_signature_by_another_key_or_after_a_change_is_refused():
    good = sign(make(), key_and_cert()[0])
    for xml, name in ((good, "someone-else"), (good.replace("ana@corp.example", "ceo@corp.example"), "idp")):
        with pytest.raises(SsoError):
            read(xml, name)


@signed
def test_an_embedded_certificate_is_not_trusted():
    key, cert = key_and_cert("attacker")
    info = "".join(cert.strip().splitlines()[1:-1])
    sig = signature("_a1").replace("</ds:Signature>", f"<ds:KeyInfo><ds:X509Data><ds:X509Certificate>{info}"
                                   "</ds:X509Certificate></ds:X509Data></ds:KeyInfo></ds:Signature>")
    with pytest.raises(SsoError):
        read(sign(make(sig=sig), key))


@signed
def test_signature_wrapping_is_refused():
    good = sign(make(), key_and_cert()[0])
    start, end = good.index("<saml:Assertion"), good.index("</saml:Assertion>") + len("</saml:Assertion>")
    original, evil = good[start:end], assertion(issuer=ISSUER, audience=SP.entity_id, acs=SP.acs_url, request_id=REQUEST,
                                                email="ceo@corp.example", id_="_evil", sig="")
    moved = [
        good[:start] + evil + original + good[end:],                                    # both, side by side
        good[:start] + evil + f"<samlp:Extensions>{original}</samlp:Extensions>" + good[end:],  # original hidden elsewhere
        good[:start] + evil.replace("<saml:Subject>", f"{original}<saml:Subject>", 1) + good[end:],  # original inside the new one
        good[:start] + evil.replace("_evil", "_a1") + original + good[end:],             # the same id twice
    ]
    for xml in moved:
        with pytest.raises(SsoError):
            read(xml)


def refused(xml: str) -> str:
    with pytest.raises(SsoError) as e:
        saml._precheck(xml.encode())
    return e.value.message


def test_documents_of_the_wrong_shape_never_reach_the_library():
    assert "acceptable XML" in refused('<!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>' + make(email="&e;"))
    assert "acceptable XML" in refused('<!DOCTYPE x [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]>' + make())
    assert "acceptable XML" in refused("not xml")
    assert "itself must be signed" in refused(make(sig=""))
    assert "outdated" in refused(make(sig=signature("_a1", method="http://www.w3.org/2000/09/xmldsig#rsa-sha1")))
    assert "outdated" in refused(make(sig=signature("_a1", digest="http://www.w3.org/2000/09/xmldsig#sha1")))
    assert "outdated" in refused(make(sig=signature("_a1", method="http://www.w3.org/2000/09/xmldsig#hmac-sha1")))
    assert "does not cover" in refused(make(sig=signature("_other")))
    assert "does not cover" in refused(make(sig=signature("")))
    assert "wrong place" in refused(make(sig=signature("_a1") * 2))
    assert "exactly one assertion" in refused(response("", issuer=ISSUER, acs=SP.acs_url, request_id=REQUEST))
    assert "encrypted" in refused(make().replace("</samlp:Response>", "<saml:EncryptedAssertion/></samlp:Response>"))
    assert "nested" in refused(make().replace("<saml:Subject>", "<saml:Advice/><saml:Subject>"))
    assert "used twice" in refused(make(id_="_r1"))
    saml._precheck(make(sig=signature("_a1", method=RSA_SHA256)).encode())


def test_oversized_and_unreadable_answers():
    for value in ("A" * (saml.MAX_BYTES * 2), "%%%"):
        with pytest.raises(SsoError):
            saml.read_response(SP, idp(), value, REQUEST)


def test_metadata_and_certificates():
    good = saml._idp_metadata(idp())
    found, _ = saml.check_idp(saml.read_metadata(good))
    assert found.entity_id == ISSUER and found.certificates == idp().certificates
    for bad in ("", "<a/>", '<!DOCTYPE a [<!ENTITY x "y">]>' + good, good.replace("HTTP-Redirect", "HTTP-POST")):
        with pytest.raises(Invalid):
            saml.read_metadata(bad)
    for bad in (key_and_cert("weak", bits=1024)[1], key_and_cert("old", days=-1)[1], "garbage"):
        with pytest.raises(Invalid):
            saml.check_certificate(bad)
    with pytest.raises(Invalid):
        saml.check_idp(saml.IdP(ISSUER, "http://idp.example/sso", idp().certificates))
    assert SP.acs_url in saml.sp_metadata(SP)
