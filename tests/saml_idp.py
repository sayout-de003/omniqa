"""A small SAML identity provider for tests. It signs with the xmlsec1 program, as real ones do with their own library."""

import base64
import subprocess
import tempfile
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa

NS = 'xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion"'
RSA_SHA256 = "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
SHA256 = "http://www.w3.org/2001/04/xmlenc#sha256"


def key_and_cert(name: str = "idp", *, bits: int = 2048, days: int = 30) -> tuple[str, str]:
    """The same name gives the same key, also when the name is left out."""
    return _key_and_cert(name, bits, days)


@lru_cache
def _key_and_cert(name: str, bits: int, days: int) -> tuple[str, str]:
    key = rsa.generate_private_key(65537, bits)
    who = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    t = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(who).issuer_name(who).public_key(key.public_key()).serial_number(1)
            .not_valid_before(t - timedelta(days=60)).not_valid_after(t + timedelta(days=days)).sign(key, hashes.SHA256()))
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    return pem.decode(), cert.public_bytes(serialization.Encoding.PEM).decode()


def at(minutes: float) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def signature(ref: str, *, method: str = RSA_SHA256, digest: str = SHA256) -> str:
    return (f'<ds:Signature xmlns:ds="http://www.w3.org/2000/09/xmldsig#"><ds:SignedInfo>'
            f'<ds:CanonicalizationMethod Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/><ds:SignatureMethod Algorithm="{method}"/>'
            f'<ds:Reference URI="#{ref}"><ds:Transforms><ds:Transform Algorithm="http://www.w3.org/2000/09/xmldsig#enveloped-signature"/>'
            f'<ds:Transform Algorithm="http://www.w3.org/2001/10/xml-exc-c14n#"/></ds:Transforms><ds:DigestMethod Algorithm="{digest}"/>'
            f'<ds:DigestValue/></ds:Reference></ds:SignedInfo><ds:SignatureValue/></ds:Signature>')


def assertion(*, issuer: str, audience: str | None, acs: str, request_id: str | None, subject: str = "subject-1",
              email: str = "ana@corp.example", id_: str = "_a1", ends: float = 5, starts: float = -1, sig: str | None = None,
              recipient: str | None = None, name_format: str = "persistent", session_at: float = 0) -> str:
    restriction = f"<saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction>" if audience else ""
    answers = f'InResponseTo="{request_id}"' if request_id else ""
    return (f'<saml:Assertion {NS} ID="{id_}" Version="2.0" IssueInstant="{at(0)}"><saml:Issuer>{issuer}</saml:Issuer>'
            f'{signature(id_) if sig is None else sig}<saml:Subject>'
            f'<saml:NameID Format="urn:oasis:names:tc:SAML:2.0:nameid-format:{name_format}">{subject}</saml:NameID>'
            f'<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer"><saml:SubjectConfirmationData {answers} '
            f'Recipient="{recipient or acs}" NotOnOrAfter="{at(ends)}"/></saml:SubjectConfirmation></saml:Subject>'
            f'<saml:Conditions NotBefore="{at(starts)}" NotOnOrAfter="{at(ends)}">{restriction}</saml:Conditions>'
            f'<saml:AuthnStatement AuthnInstant="{at(session_at)}" SessionIndex="_s1"><saml:AuthnContext><saml:AuthnContextClassRef>'
            'urn:oasis:names:tc:SAML:2.0:ac:classes:Password</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement>'
            '<saml:AttributeStatement><saml:Attribute Name="email" NameFormat="urn:oasis:names:tc:SAML:2.0:attrname-format:basic">'
            f'<saml:AttributeValue>{email}</saml:AttributeValue></saml:Attribute></saml:AttributeStatement></saml:Assertion>')


def response(inner: str, *, issuer: str, acs: str, request_id: str | None, status: str = "Success") -> str:
    answers = f'InResponseTo="{request_id}"' if request_id else ""
    return (f'<samlp:Response {NS} ID="_r1" Version="2.0" IssueInstant="{at(0)}" Destination="{acs}" {answers}>'
            f'<saml:Issuer>{issuer}</saml:Issuer><samlp:Status><samlp:StatusCode '
            f'Value="urn:oasis:names:tc:SAML:2.0:status:{status}"/></samlp:Status>{inner}</samlp:Response>')


def sign(xml: str, key: str) -> str:
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "key.pem").write_text(key)
        (Path(d) / "in.xml").write_text(xml)
        # Since 1.3 the program uses a key without a name only when told so.
        version = subprocess.run(["xmlsec1", "--version"], capture_output=True, text=True, check=True).stdout.split()[1]
        lax = ["--lax-key-search"] if tuple(map(int, version.split(".")[:2])) >= (1, 3) else []
        done = subprocess.run(["xmlsec1", "--sign", *lax, "--privkey-pem", f"{d}/key.pem",
                               "--id-attr:ID", "urn:oasis:names:tc:SAML:2.0:assertion:Assertion", f"{d}/in.xml"],
                              capture_output=True, text=True, check=True)
        return done.stdout


def encode(xml: str) -> str:
    return base64.b64encode(xml.encode()).decode()
