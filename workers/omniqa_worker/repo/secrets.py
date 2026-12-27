"""Finds committed credentials, and removes them from every excerpt that leaves the worker."""

import math
import re

PATTERNS = [
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}\b")),
    ("stripe_live_key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("private_key", re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----(?:[\s\S]*?-----END (?:[A-Z]+ )?PRIVATE KEY-----)?")),
    ("url_password", re.compile(r"(?<=://)[^\s:/@'\"{}$<]+:[^\s/@'\"{}$<]{4,}(?=@)")),
]
ASSIGNED = re.compile(
    r"""(?i)\b[\w-]*(?:password|passwd|secret|api_?key|access_?token|auth_?token|private_?key)[\w-]*["']?\s*[:=]\s*(["'])(?P<v>[^"'\s]{8,200})\1""")
_PLACEHOLDER = re.compile(r"(?i)example|change.?me|placeholder|your[_-]|xxx|\*\*\*|<.*>|\$\{|\{\{|dummy|sample|process\.env|os\.environ")


def entropy(s: str) -> float:
    return -sum(p * math.log2(p) for p in (s.count(c) / len(s) for c in set(s)))


def find(text: str) -> list[tuple[str, int, str]]:
    """(rule, offset, confidence)"""
    out = [(rule, m.start(), "high") for rule, rx in PATTERNS if rule != "url_password" for m in rx.finditer(text)]
    taken = {o for _, o, _ in out}
    for m in ASSIGNED.finditer(text):
        v = m["v"]
        if _PLACEHOLDER.search(v) or any(m.start() <= o < m.end() for o in taken):
            continue
        out.append(("hardcoded_credential", m.start(), "medium" if entropy(v) >= 3.3 else "low"))
    return out


def redact(text: str) -> str:
    for _, rx in PATTERNS:
        text = rx.sub("[redacted]", text)
    return ASSIGNED.sub(lambda m: m[0].replace(m["v"], "[redacted]"), text)
