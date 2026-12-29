"""Proof that a customer owns the site it tests.

A public site that nobody proved to own can only be looked at: every rule that asks for a project's autonomy goes through
`autonomy` here, and gets "observe" for such a site. Destructive steps, active security tests and load tests are refused.
Addresses that only the customer's own computer can reach need no proof. Neither do names that can never exist on the
public internet, such as shop.test.

The proof is a DNS record, which also covers subdomains, or a file on the site, which covers exactly that host.
"""

import ipaddress
import secrets
from urllib.parse import urlsplit

import httpx
from omniqa_contracts.enums import Autonomy
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from ...core.config import get_settings
from ...core.errors import Conflict, Forbidden, Invalid
from ...db.models import Environment, Project, SiteProof, now
from .service import looks_private

PATH = "/.well-known/omniqa-verification.txt"
_NEVER_PUBLIC = (".test", ".example", ".invalid")  # RFC 2606
MOST_BYTES = 4096


def site(env: Environment) -> str:
    """The host that needs a proof, or "" when none is needed."""
    host = (urlsplit(env.base_url or "").hostname or "").rstrip(".").lower()
    return "" if not host or looks_private(host) or host.endswith(_NEVER_PUBLIC) else host


def _covering(host: str) -> list[str]:
    """The host and the domains above it. A proof for a top-level domain does not exist."""
    labels = host.split(".")
    return [".".join(labels[i:]) for i in range(len(labels) - 1)]


def find(db: Session, env: Environment) -> SiteProof | None:
    """The valid proof for this environment's site."""
    host = site(env)
    if not host:
        return None
    rows = db.scalars(select(SiteProof).where(
        SiteProof.organization_id == env.organization_id, SiteProof.host.in_(_covering(host)),
        SiteProof.verified_at.is_not(None)))
    return next((r for r in rows if r.host == host or r.method == "dns"), None)


def proven(env: Environment) -> bool:
    if not get_settings().require_site_proof or not site(env):
        return True
    db = object_session(env)
    return db is not None and find(db, env) is not None


def autonomy(project: Project, env: Environment | None) -> Autonomy:
    """What OmniQA may do to this environment, whatever the project allows elsewhere."""
    return Autonomy(project.autonomy) if env is None or proven(env) else Autonomy.OBSERVE


def need(env: Environment, what: str) -> None:
    if not proven(env):
        raise Forbidden(f"{what} need proof that {site(env)} is yours. Add it under Connections.", code="site_not_proven")


def reached_from_cloud(db: Session, env: Environment) -> bool:
    """The file was read by our own server, so the site is on the public internet for certain."""
    proof = find(db, env)
    return proof is not None and proof.method == "file"


def challenge(db: Session, env: Environment) -> SiteProof:
    """The record to prove with. It stays the same until the site is proven."""
    host = site(env)
    if not host:
        raise Invalid("This address needs no proof.")
    row = db.scalar(select(SiteProof).where(SiteProof.organization_id == env.organization_id, SiteProof.host == host))
    if row is None:
        row = SiteProof(organization_id=env.organization_id, host=host, challenge=secrets.token_urlsafe(24))
        db.add(row)
        db.flush()
    return row


def value(row: SiteProof) -> str:
    return f"omniqa-verification={row.challenge}"


def look(host: str, wanted: str) -> str:
    """How the site proves itself: "file" or "dns". Raises Conflict when it does not. Uses the network, not the database."""
    from ..notifications.safe_http import DeliveryBlocked, request
    from ..sso.service import _txt_records, txt_name

    try:
        r = request("GET", f"https://{host}{PATH}", timeout=8, max_bytes=MOST_BYTES)
        if r.status_code == 200 and r.text.strip() == wanted:
            return "file"
    except (httpx.HTTPError, DeliveryBlocked, Invalid):
        pass  # the DNS record can still be there
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if wanted in _txt_records(host):
            return "dns"
    raise Conflict(f"Found neither the file https://{host}{PATH} nor the TXT record {txt_name(host)} with the expected value. "
                   "DNS changes can take some hours.", code="site_not_proven")


def accept(row: SiteProof, method: str) -> None:
    row.method, row.verified_at = method, now()
