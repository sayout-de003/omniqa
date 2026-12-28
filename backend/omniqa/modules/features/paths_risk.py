import re

_CRITICAL = r"payment|checkout|refund|billing|invoice|auth\.login|payout|transfer"
_HIGH = r"auth\.|admin|user|account|order|cart|permission|role|token|upload|export|\.delete"


def risk_of(key: str) -> str:
    return "critical" if re.search(_CRITICAL, key) else "high" if re.search(_HIGH, key) else "medium"
