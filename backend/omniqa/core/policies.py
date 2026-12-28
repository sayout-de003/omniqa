"""Rules an organisation sets for itself, stored in organizations.settings["policies"]. `enforce` runs on every request."""

import ipaddress
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from omniqa_contracts.enums import Autonomy
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .client_ip import inside, parse
from .errors import Forbidden, Invalid, Unauthenticated

if TYPE_CHECKING:
    from .context import Principal

LEVELS = [Autonomy.OBSERVE, Autonomy.TEST, Autonomy.REPAIR]


class Policies(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mfa_required: bool = Field(False, description="Members who sign in with a password also need a second factor")
    sso_required: bool = Field(False, description="Members have to use single sign-on. Owners with MFA can still use a password")
    ip_allowlist: list[str] = Field([], max_length=200, description="IPv4 and IPv6 addresses or ranges. Empty = anywhere")
    max_autonomy: Autonomy = Field(Autonomy.REPAIR, description="The most any project may let OmniQA do")
    session_hours: int | None = Field(None, ge=1, le=24 * 90, description="Sign in again after this many hours")
    retention_min_days: int = Field(1, ge=1, le=3650)
    retention_max_days: int = Field(3650, ge=1, le=3650)

    @field_validator("ip_allowlist")
    @classmethod
    def _networks(cls, value: list[str]) -> list[str]:
        out = []
        for v in value:
            try:
                n = ipaddress.ip_network(v.strip(), strict=False)
            except ValueError:
                raise ValueError(f"{v[:60]!r} is not an IP address or range") from None
            if isinstance(n, ipaddress.IPv6Network) and n.network_address.ipv4_mapped and n.prefixlen >= 96:
                n = ipaddress.ip_network(f"{n.network_address.ipv4_mapped}/{n.prefixlen - 96}")
            out.append(str(n))
        return list(dict.fromkeys(out))

    @model_validator(mode="after")
    def _bounds(self):
        if self.retention_min_days > self.retention_max_days:
            raise ValueError("The shortest retention is longer than the longest one")
        return self

    @classmethod
    def of(cls, settings: dict[str, Any] | None) -> "Policies":
        return cls.model_validate((settings or {}).get("policies", {}))

    def allows_ip(self, ip: str) -> bool:
        return not self.ip_allowlist or inside(parse(ip), [ipaddress.ip_network(n) for n in self.ip_allowlist])

    def check_autonomy(self, autonomy: str) -> None:
        if LEVELS.index(Autonomy(autonomy)) > LEVELS.index(self.max_autonomy):
            raise Invalid(f"Your organization allows at most \"{self.max_autonomy}\" here.", code="policy_autonomy")

    def cap_autonomy(self, autonomy: str) -> Autonomy:
        return min(Autonomy(autonomy), self.max_autonomy, key=LEVELS.index)

    def check_retention(self, days: int) -> None:
        if not self.retention_min_days <= days <= self.retention_max_days:
            raise Invalid(f"Your organization keeps data between {self.retention_min_days} and "
                          f"{self.retention_max_days} days.", code="policy_retention")


def access_problem(p: Policies, who: "Principal", role: str) -> str | None:
    """Why this session may not enter the organisation: sso_required | mfa_required | None. The identity provider
    answers for the second factor of an SSO session. An owner with MFA can always get in, so that a broken identity
    provider does not lock the organisation out."""
    if who.kind != "user" or who.method == "sso":
        return None
    if p.sso_required and not (role == "owner" and who.mfa_at):
        return "sso_required"
    if p.mfa_required and not who.mfa_at:
        return "mfa_required"
    return None


def enforce(p: Policies, who: "Principal", role: str, ip: str) -> None:
    if not p.allows_ip(ip):
        raise Forbidden("Your organization does not allow access from this network.", code="ip_not_allowed")
    problem = access_problem(p, who, role)
    if problem == "sso_required":
        raise Forbidden("Your organization requires single sign-on. Owners can also use a password and MFA.",
                        code="sso_required")
    if problem == "mfa_required":
        raise Forbidden("Your organization requires a second factor. Set up MFA, then sign in again.", code="mfa_required")
    if who.kind == "user" and p.session_hours and who.signed_in_at and \
            datetime.now(UTC) - who.signed_in_at > timedelta(hours=p.session_hours):
        raise Unauthenticated("Your session has ended. Sign in again.", code="session_expired")
