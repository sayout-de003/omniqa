"""Test data must not hold a real card number or a real credential. A match is refused, not masked."""

import re
from typing import Any

from ...core.errors import Invalid

# Numbers that card companies and payment providers publish for tests.
_TEST_CARDS = {
    "4242424242424242", "4111111111111111", "4012888888881881", "4000056655665556", "4000000000000002", "4000000000009995",
    "4000000000003220", "4000002500003155", "5555555555554444", "2223003122003222", "5200828282828210", "5105105105105100",
    "378282246310005", "371449635398431", "6011111111111117", "6011000990139424", "30569309025904", "38520000023237",
    "3056930009020004", "36227206271667", "3566002020360505", "3530111333300000", "6200000000000005",
}
_CARD = re.compile(r"(?<![\d.])(?:\d[ -]?){12,18}\d(?![\d.])")
_CREDENTIAL = [re.compile(p) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
    r"\b(?:sk|pk|rk)_live_[A-Za-z0-9]{8,}", r"\bsk-[\w-]{20,}", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}", r"\bgithub_pat_\w{20,}",
    r"\bglpat-[\w-]{16,}", r"\bxox[abeprs]-[\w-]{10,}", r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b", r"\bAIza[\w-]{30,}", r"\bya29\.[\w-]{20,}",
    r"\beyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{5,}", r"\bSG\.[\w-]{16,}\.[\w-]{16,}", r"\bnpm_[A-Za-z0-9]{30,}", r"\bwhsec_[A-Za-z0-9]{20,}",
    r"(?i)\b[a-z][a-z0-9+.-]*://[^\s:/@]+:[^\s@/]+@", r"(?i)\bbearer\s+[\w.~+/-]{20,}")]
_SECRET_FIELD = re.compile(r"(?i)(^|[_\W])(pass(word|wd|phrase|code)?|pwd|secret|token|api_?key|access_?key|private_?key|client_?secret|cvv|cvc|pin)($|[_\W])")


def _luhn(digits: str) -> bool:
    total = 0
    for i, d in enumerate(reversed(digits)):
        n = int(d) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def problem(value: Any) -> str | None:
    text = str(value)
    for m in _CARD.finditer(text):
        digits = re.sub(r"\D", "", m[0])
        if digits not in _TEST_CARDS and digits[0] in "23456" and _luhn(digits):
            return "looks like a real card number. Use a number that your payment provider publishes for tests"
    if any(p.search(text) for p in _CREDENTIAL):
        return "looks like a real credential"
    return None


def secret_field(name: str) -> bool:
    return bool(_SECRET_FIELD.search(re.sub(r"(?<=[a-z])(?=[A-Z])", "_", name)))


def check(value: Any, where: str) -> None:
    """Looks into lists and objects too. A literal in a field with a name such as password is refused as well."""
    if isinstance(value, dict):
        for k, v in value.items():
            check(k, where)
            if secret_field(str(k)) and isinstance(v, str | int) and not isinstance(v, bool) and str(v) and "{{" not in str(v):
                raise Invalid(f"{where}: '{k}' holds a fixed secret. Use a test account, or the password generator for a made-up one.",
                              code="looks_real")
            check(v, f"{where}.{k}" if where else str(k))
    elif isinstance(value, list | tuple):
        for i, v in enumerate(value):
            check(v, f"{where}[{i + 1}]")
    elif value is not None and not isinstance(value, bool) and (found := problem(value)):
        raise Invalid(f"{where}: this {found}.", code="looks_real")
