"""SAML 2.0 web browser SSO: redirect binding for the request, POST binding for the response.

pysaml2 parses the XML (with defusedxml), and the xmlsec1 program checks signatures. The library's defaults are more
liberal than we want, so `_precheck` first reduces the document to one shape: one response with one assertion, unique
ids, and signatures only where they belong. A wrapped or moved assertion has no place left to hide. `_strict` afterwards
insists on everything SAML leaves optional: audience, time window, recipient and InResponseTo.
"""

import base64
import binascii
import calendar
import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any
from xml.sax.saxutils import escape, quoteattr

import defusedxml.ElementTree as SafeET
import structlog
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.hazmat.primitives.serialization import Encoding

from ...core.errors import Invalid, Unavailable
from ..notifications.safe_http import check_target
from .errors import SsoError

log = structlog.get_logger()
logging.getLogger("saml2").setLevel(logging.CRITICAL)  # its error messages quote whole responses, with personal data
MAX_BYTES = 512 * 1024
SKEW = 60
P, A, DS, MD = ("urn:oasis:names:tc:SAML:2.0:protocol", "urn:oasis:names:tc:SAML:2.0:assertion",
                "http://www.w3.org/2000/09/xmldsig#", "urn:oasis:names:tc:SAML:2.0:metadata")
REDIRECT, POST = ("urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect", "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST")
BEARER = "urn:oasis:names:tc:SAML:2.0:cm:bearer"
TRANSIENT = "urn:oasis:names:tc:SAML:2.0:nameid-format:transient"
_MORE = "http://www.w3.org/2001/04/xmldsig-more#"
SIGNATURE_ALGORITHMS = {f"{_MORE}{k}-sha{n}" for k in ("rsa", "ecdsa") for n in (256, 384, 512)}
DIGEST_ALGORITHMS = {"http://www.w3.org/2001/04/xmlenc#sha256", f"{_MORE}sha384", "http://www.w3.org/2001/04/xmlenc#sha512"}
EMAIL_ATTRIBUTES = ("email", "mail", "emailaddress", "email_address", "urn:oid:0.9.2342.19200300.100.1.3",
                    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")
NAME_ATTRIBUTES = ("displayname", "name", "urn:oid:2.16.840.1.113730.3.1.241",
                   "http://schemas.microsoft.com/identity/claims/displayname")


@dataclass(frozen=True)
class IdP:
    entity_id: str
    sso_url: str
    certificates: tuple[str, ...]  # PEM
    email_attribute: str | None = None


@dataclass(frozen=True)
class Sp:
    """Our side. Every connection has its own entity id, so an assertion for one means nothing to another."""

    entity_id: str
    acs_url: str


# ---------------------------------------------------------------- configuration
def check_certificate(value: str) -> tuple[str, datetime]:
    """PEM or bare base64 -> (PEM, end of validity)."""
    text = value.strip()
    if "-----BEGIN" not in text:
        text = f"-----BEGIN CERTIFICATE-----\n{''.join(text.split())}\n-----END CERTIFICATE-----"
    try:
        cert = x509.load_pem_x509_certificate(text.encode())
        key = cert.public_key()
    except ValueError:
        raise Invalid("The certificate cannot be read. Paste the X.509 certificate in PEM form.") from None
    if not (isinstance(key, rsa.RSAPublicKey) and key.key_size >= 2048
            or isinstance(key, ec.EllipticCurvePublicKey) and key.key_size >= 256):
        raise Invalid("The certificate's key is too weak. Use RSA with at least 2048 bits, or an elliptic curve.")
    if cert.not_valid_after_utc < datetime.now(UTC):
        raise Invalid("The certificate has expired.")
    return cert.public_bytes(Encoding.PEM).decode(), cert.not_valid_after_utc


def read_metadata(xml: str) -> IdP:
    """Takes the entity id, the redirect address and the signing certificates. Everything else is ignored."""
    try:
        root = SafeET.fromstring(xml.encode(), forbid_dtd=True)
    except Exception:
        raise Invalid("The metadata is not readable XML.") from None
    entity = root if root.tag == f"{{{MD}}}EntityDescriptor" else None
    if entity is None:
        raise Invalid("Paste the metadata of one identity provider. It starts with EntityDescriptor.")
    idp = entity.find(f"{{{MD}}}IDPSSODescriptor")
    sso = [s.get("Location", "") for s in (idp.findall(f"{{{MD}}}SingleSignOnService") if idp is not None else [])
           if s.get("Binding") == REDIRECT]
    if not sso or not entity.get("entityID"):
        raise Invalid("The metadata has no identity provider with the HTTP-Redirect binding.")
    certs = ["".join((c.text or "").split()) for k in idp.findall(f"{{{MD}}}KeyDescriptor")
             if k.get("use") in (None, "signing") for c in k.iter(f"{{{DS}}}X509Certificate")]
    return IdP(entity.get("entityID"), sso[0], tuple(dict.fromkeys(certs)))


def check_idp(idp: IdP) -> tuple[IdP, datetime]:
    """Normalised copy and the date on which the last certificate ends."""
    check_target(idp.sso_url)
    if not idp.certificates or len(idp.certificates) > 5:
        raise Invalid("Give between one and five signing certificates.")
    checked = [check_certificate(c) for c in idp.certificates]
    return (IdP(idp.entity_id, idp.sso_url, tuple(pem for pem, _ in checked), idp.email_attribute),
            max(end for _, end in checked))


def sp_metadata(sp: Sp) -> str:
    return (f'<?xml version="1.0"?>\n<md:EntityDescriptor xmlns:md="{MD}" entityID={quoteattr(sp.entity_id)}>'
            f'<md:SPSSODescriptor AuthnRequestsSigned="false" WantAssertionsSigned="true" protocolSupportEnumeration="{P}">'
            '<md:NameIDFormat>urn:oasis:names:tc:SAML:2.0:nameid-format:persistent</md:NameIDFormat>'
            f'<md:AssertionConsumerService Binding="{POST}" Location={quoteattr(sp.acs_url)} index="0" isDefault="true"/>'
            '</md:SPSSODescriptor></md:EntityDescriptor>\n')


def _idp_metadata(idp: IdP) -> str:
    """Built from the checked fields only, so nothing else from the customer's file reaches the library."""
    keys = "".join(
        f'<md:KeyDescriptor use="signing"><ds:KeyInfo xmlns:ds="{DS}"><ds:X509Data><ds:X509Certificate>'
        f'{escape("".join(pem.strip().splitlines()[1:-1]))}</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>'
        for pem in idp.certificates)
    return (f'<md:EntityDescriptor xmlns:md="{MD}" entityID={quoteattr(idp.entity_id)}>'
            f'<md:IDPSSODescriptor protocolSupportEnumeration="{P}">{keys}'
            f'<md:SingleSignOnService Binding="{REDIRECT}" Location={quoteattr(idp.sso_url)}/>'
            '</md:IDPSSODescriptor></md:EntityDescriptor>')


@lru_cache
def _xmlsec() -> str:
    path = shutil.which("xmlsec1")
    if not path:
        raise Unavailable("SAML is not available: the xmlsec1 program is not installed on this server.",
                          code="saml_unavailable")
    return path


def _client(sp: Sp, idp: IdP):
    # Imported here: loading the library parses its XML schemas, which takes a second.
    from saml2.client import Saml2Client
    from saml2.config import SPConfig

    config = SPConfig().load({
        "entityid": sp.entity_id, "xmlsec_binary": _xmlsec(), "metadata": {"inline": [_idp_metadata(idp)]},
        "accepted_time_diff": SKEW, "delete_tmpfiles": True, "allow_unknown_attributes": True,
        "only_use_keys_in_metadata": True,
        "service": {"sp": {
            "endpoints": {"assertion_consumer_service": [(sp.acs_url, POST)]}, "allow_unsolicited": False,
            "authn_requests_signed": False, "want_assertions_signed": True, "want_response_signed": False}},
    })
    return Saml2Client(config=config)


# ---------------------------------------------------------------- the exchange
def start(sp: Sp, idp: IdP, relay_state: str, *, reauthenticate: bool) -> tuple[str, str]:
    """(request id, address to send the browser to)"""
    request_id, info = _client(sp, idp).prepare_for_authenticate(
        entityid=idp.entity_id, relay_state=relay_state, binding=REDIRECT, response_binding=POST, sign=False,
        **({"force_authn": "true"} if reauthenticate else {}))
    return request_id, dict(info["headers"])["Location"]


def read_response(sp: Sp, idp: IdP, encoded: str, request_id: str) -> dict[str, Any]:
    """Checks everything and returns {subject, email, name, authenticated_at}."""
    if len(encoded) > MAX_BYTES * 4 // 3:
        raise SsoError("invalid_response", "The SAML response is too large.")
    try:
        xml = base64.b64decode("".join(encoded.split()), validate=True)
        text = xml.decode("utf-8")
    except (binascii.Error, ValueError):
        raise SsoError("invalid_response", "The SAML response is not readable.") from None
    _precheck(xml)
    client = _client(sp, idp)
    try:
        response = client.parse_authn_request_response(
            base64.b64encode(text.encode()).decode(), POST, outstanding={request_id: "/"},
            conv_info={"entity_id": sp.acs_url, "remote_addr": "0.0.0.0"})  # noqa: S104 - means "do not compare"
    except Exception as e:
        # The library raises many types, some of them plain Exception. Its messages can hold the whole document.
        log.warning("saml_response_rejected", error_type=type(e).__name__)
        raise SsoError("invalid_response", f"The SAML response was refused: {type(e).__name__}. Check the certificate, the "
                       "audience, the ACS address and the clocks.") from None
    if response is None or response.assertion is None:
        raise SsoError("invalid_response", "The SAML response was refused.")
    return _strict(sp, idp, response, request_id)


def _bad(message: str) -> SsoError:
    return SsoError("invalid_response", f"The SAML response was refused: {message}")


def _precheck(xml: bytes) -> None:
    try:
        root = SafeET.fromstring(xml, forbid_dtd=True)  # no DTD: no entities, no external files, no expansion bombs
    except Exception:
        raise _bad("it is not acceptable XML.") from None
    if root.tag != f"{{{P}}}Response":
        raise _bad("it is not a Response.")
    elements = list(root.iter())
    if any(e.tag == f"{{{A}}}EncryptedAssertion" for e in elements):
        raise _bad("it is encrypted. Turn off assertion encryption at the identity provider. TLS already protects it.")
    if any(e.tag in (f"{{{A}}}EncryptedID", f"{{{A}}}EncryptedAttribute", f"{{{A}}}Advice") for e in elements):
        raise _bad("it has encrypted or nested parts.")
    assertions = [e for e in elements if e.tag == f"{{{A}}}Assertion"]
    if len(assertions) != 1 or assertions[0] not in list(root):
        raise _bad("it must hold exactly one assertion.")
    assertion = assertions[0]
    if sum(e.tag == f"{{{P}}}Response" for e in elements) != 1:
        raise _bad("it must hold exactly one response.")
    ids = [v for e in elements for k, v in e.attrib.items() if k.rpartition("}")[2].lower() == "id"]
    if len(ids) != len(set(ids)):
        raise _bad("an id is used twice.")
    signatures = [e for e in elements if e.tag == f"{{{DS}}}Signature"]
    placed = [s for parent in (root, assertion) for s in parent if s.tag == f"{{{DS}}}Signature"]
    if len(signatures) != len(placed) or not any(s in list(assertion) for s in placed):
        raise _bad("the assertion itself must be signed.")
    for parent in (root, assertion):
        mine = [s for s in parent if s in placed]
        if len(mine) > 1 or (mine and list(parent).index(mine[0]) != 1):  # right after Issuer, as the schema says
            raise _bad("a signature is in the wrong place.")
        for s in mine:
            info = s.find(f"{{{DS}}}SignedInfo")
            refs = info.findall(f"{{{DS}}}Reference") if info is not None else []
            if len(refs) != 1 or not parent.get("ID") or refs[0].get("URI") != f"#{parent.get('ID')}":
                raise _bad("a signature does not cover the element it is in.")
            method = info.find(f"{{{DS}}}SignatureMethod")
            digest = refs[0].find(f"{{{DS}}}DigestMethod")
            if method is None or digest is None or method.get("Algorithm") not in SIGNATURE_ALGORITHMS or \
                    digest.get("Algorithm") not in DIGEST_ALGORITHMS:
                raise _bad("it is signed with an outdated algorithm. Use SHA-256 or better.")


def _time(value: str) -> datetime:
    from saml2.time_util import str_to_time

    return datetime.fromtimestamp(calendar.timegm(str_to_time(value)), UTC)


def _strict(sp: Sp, idp: IdP, response, request_id: str) -> dict[str, Any]:
    a, now, skew = response.assertion, datetime.now(UTC), timedelta(seconds=SKEW)
    issuers = [a.issuer] + ([response.response.issuer] if response.response.issuer else [])
    if any(i is None or (i.text or "").strip() != idp.entity_id for i in issuers):
        raise _bad("it comes from another identity provider.")
    if response.response.in_response_to != request_id:
        raise _bad("it does not answer this sign-in.")
    c = a.conditions
    if c is None or not c.not_on_or_after or not c.audience_restriction:
        raise _bad("it has no audience or no end of validity.")
    if any(sp.entity_id not in [(x.text or "").strip() for x in r.audience] for r in c.audience_restriction):
        raise _bad("it is meant for another application.")
    if now >= _time(c.not_on_or_after) + skew or (c.not_before and now < _time(c.not_before) - skew):
        raise _bad("it is not valid at this time.")
    confirmed = False
    for s in a.subject.subject_confirmation:
        d = s.subject_confirmation_data
        confirmed |= bool(s.method == BEARER and d is not None and d.recipient == sp.acs_url
                          and d.in_response_to == request_id and d.not_on_or_after and now < _time(d.not_on_or_after) + skew)
    if not confirmed:
        raise _bad("nothing in it says that the person using this browser is its subject.")
    name_id = a.subject.name_id
    subject = (name_id.text or "").strip() if name_id is not None else ""
    if not subject or len(subject) > 500:
        raise _bad("it names no person.")
    if name_id.format == TRANSIENT:
        raise _bad("its NameID changes with every sign-in. Send a persistent id or the email address.")
    values: dict[str, str] = {}
    for statement in a.attribute_statement:
        for attribute in statement.attribute:
            texts = [(v.text or "").strip() for v in attribute.attribute_value]
            for key in (attribute.name, attribute.friendly_name):
                if key and texts and texts[0]:
                    values.setdefault(key.lower(), texts[0])
    wanted = (idp.email_attribute.lower(),) if idp.email_attribute else EMAIL_ATTRIBUTES
    email = next((values[k] for k in wanted if k in values), None)
    if not email and not idp.email_attribute and "@" in subject:
        email = subject
    at = a.authn_statement[0].authn_instant if a.authn_statement else None
    return {"subject": subject, "email": email, "name": next((values[k] for k in NAME_ATTRIBUTES if k in values), ""),
            "authenticated_at": _time(at).isoformat() if at else None}
