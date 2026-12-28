"""Built-in payment provider for demonstration. No money moves and nothing leaves the application.

A card number has 16 digits. Numbers that end in 0002 are declined, all others are accepted.
"""

import re
import secrets
import time

ANSWER_SECONDS = 0.3


class Declined(Exception):
    pass


def valid_card(number: str) -> bool:
    return re.fullmatch(r"\d{16}", number.replace(" ", ""), re.ASCII) is not None


def charge(number: str, amount_cents: int) -> str:
    time.sleep(ANSWER_SECONDS)
    if number.replace(" ", "").endswith("0002"):
        raise Declined
    return f"pay_{secrets.token_hex(8)}"


def refund(amount_cents: int) -> str:
    return f"ref_{secrets.token_hex(8)}"
