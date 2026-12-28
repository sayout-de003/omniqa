"""Plans and prices. Monthly prices come from the PRD (INR, before tax, illustrative). The allowances and overage
rates are placeholders for the business to set; nothing else in the code depends on their values."""

from dataclasses import dataclass, field

GB = 1024**3
METERS = ("browser_seconds", "desktop_seconds", "api_requests", "analysis_seconds", "sandbox_seconds",
          "llm_input_tokens", "llm_output_tokens", "evidence_bytes", "video_seconds", "load_requests", "mobile_seconds")
# Overage price: paise per `unit` of the meter.
OVERAGE = {
    "browser_seconds": (3600, 4000), "desktop_seconds": (3600, 12000), "api_requests": (10_000, 1000),
    "analysis_seconds": (3600, 3000), "sandbox_seconds": (3600, 4000), "llm_input_tokens": (1_000_000, 40000),
    "llm_output_tokens": (1_000_000, 200000), "evidence_bytes": (GB, 500), "video_seconds": (3600, 1000),
    "load_requests": (1_000_000, 1000), "mobile_seconds": (3600, 12000),
}


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    price_paise: int | None  # None = by contract
    projects: int | None
    members: int | None
    local_agents: int | None
    concurrent_runs: int | None
    monthly: dict[str, float | None] = field(default_factory=dict)
    features: frozenset[str] = frozenset()


def _allowance(browser_h, desktop_h, api, analysis_h, sandbox_h, tokens_in_m, tokens_out_m, evidence_gb, video_h, load_m):
    values = (browser_h * 3600, desktop_h * 3600, api, analysis_h * 3600, sandbox_h * 3600, tokens_in_m * 1_000_000,
              tokens_out_m * 1_000_000, evidence_gb * GB, video_h * 3600, load_m * 1_000_000,
              desktop_h * 3600)  # mobile gets as much time as desktop
    return {m: float(v) for m, v in zip(METERS, values, strict=True)}


_DEV = frozenset({"private_repositories", "repair_proposals", "ci"})
_TEAM = _DEV | {"quality_gates", "webhooks"}
_ENTERPRISE = _TEAM | {"sso", "scim", "ip_rules", "customer_keys"}

PLANS = {p.key: p for p in (
    Plan("free", "Free", 0, 1, 1, 1, 1, _allowance(2, 0, 2_000, 1, 0, 0.5, 0.1, 1, 0, 0.01)),
    Plan("developer", "Developer", 99_900, 3, 3, 3, 1, _allowance(20, 2, 50_000, 5, 2, 5, 1, 10, 2, 0.2), _DEV),
    Plan("startup", "Startup", 399_900, 10, 10, 10, 3, _allowance(100, 10, 250_000, 20, 10, 20, 4, 50, 10, 1), _TEAM),
    Plan("growth", "Growth", 999_900, 30, 30, 25, 8, _allowance(300, 30, 1_000_000, 60, 40, 60, 12, 200, 40, 5), _TEAM),
    Plan("business", "Business", 2_499_900, 100, 100, 100, 20,
         _allowance(1000, 100, 5_000_000, 200, 150, 200, 40, 1000, 150, 20), _TEAM),
    Plan("enterprise", "Enterprise", None, None, None, None, None, dict.fromkeys(METERS), _ENTERPRISE),
)}
