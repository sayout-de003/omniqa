"""Reads the first number in a text that was written for people: "1.234,56 €", "($12.50)", "3 items".

A text that can mean two numbers gives none. A wrong amount would turn into a false defect.
"""

import re
import unicodedata
from decimal import Decimal

from .errors import TestDefect

# Languages by how they write one thousand and a half. Used only to decide what 1,234 and 1.234 mean.
_COMMA_GROUPS = {"en", "zh", "ja", "ko", "th", "he", "hi", "bn", "ta", "te", "mr", "gu", "ur", "ms", "fil", "ga", "cy"}
_POINT_GROUPS = {"de", "es", "it", "nl", "pt", "da", "tr", "id", "el", "vi", "ro", "hr", "sr", "sl", "ca", "gl", "eu", "is"}
_COMMA_COUNTRY = {"mx", "ch", "us", "gb"}  # es-MX writes 1,234; Switzerland uses an apostrophe, so it decides nothing

_SIGNS = "$€£¥₹₩₽₺₫₪฿₴₦₱₡₲₵₸₼₾"
_CODES = ("USD|EUR|GBP|CHF|JPY|CNY|INR|SEK|NOK|DKK|PLN|CZK|HUF|RON|BGN|TRY|RUB|UAH|BRL|MXN|ARS|CLP|COP|PEN|AUD|CAD|NZD|SGD|HKD|"
          "TWD|KRW|THB|IDR|MYR|PHP|VND|ILS|AED|SAR|QAR|EGP|MAD|NGN|KES|GHS|ZAR|PKR|BDT|LKR")
_CURRENCY = rf"(?:[A-Z]{{0,3}}[{_SIGNS}]|{_CODES}|Rs\.?|[Kk]r\.?|zł|Kč|Ft|lei|лв\.?)"
# A narrow or no-break space only ever groups digits. An ordinary space may also separate two numbers.
_TOKEN = re.compile(r"\d+(?:[.,'\u00a0]\d+| \d{3}(?![\d]))*")
_BEFORE = re.compile(rf"(?P<sign>[+-])?(?P<gap>[ \u00a0]*)(?P<currency>{_CURRENCY})?[ \u00a0]*(?P<inner>[+-])?$")
_AFTER = re.compile(rf"[ \u00a0]*(?P<currency>{_CURRENCY})(?!\w)")
_MAGNITUDE = re.compile(r"[ \u00a0]?(?:k|K|m|M|b|B|bn|Bn|mn|mln|mio|Mio|Mrd|tsd|Tsd|thousand|million|billion|trillion|lakh|crore)\.?(?!\w)")
MAX_DIGITS = 30


def _plain(text: str) -> str:
    out = []
    for c in text:
        if c in "\u202f\u2009\u2007\u2008":
            c = "\u00a0"
        elif c in "\u2212\u2013\u2014\u2012\u2010\u2011\ufe63\uff0d":
            c = "-"
        elif c in "\u2019\u02bc\u066c":
            c = "'"
        elif c in "\u200e\u200f\u202a\u202c\u2066\u2069\u200b\ufeff":  # direction marks around amounts
            continue
        elif c == "\u066b":
            c = ","
        elif c.isdecimal() and not c.isascii():
            c = str(unicodedata.decimal(c))
        out.append(c)
    return "".join(out).strip()


def _grouped(whole: str, separator: str) -> bool:
    """1.234.567, or 12,34,567 as in India."""
    parts = whole.split(separator)
    if len(parts) < 2 or len(parts[-1]) != 3 or parts[0].startswith("0"):
        return False
    western = 1 <= len(parts[0]) <= 3 and all(len(p) == 3 for p in parts[1:])
    indian = separator == "," and 1 <= len(parts[0]) <= 2 and len(parts) > 2 and all(len(p) == 2 for p in parts[1:-1])
    return western or indian


def _groups_with(separator: str, lang: str, currency: str) -> bool:
    """Whether something besides the digits says that this separator marks thousands."""
    language, _, rest = lang.lower().replace("_", "-").partition("-")
    country = rest.split("-")[-1]
    if country == "ch":
        return False
    if separator == ",":
        return language in _COMMA_GROUPS or country in _COMMA_COUNTRY or currency[-1:] in tuple("$£₹¥₩")
    return language in _POINT_GROUPS and country not in _COMMA_COUNTRY


def _value(token: str, lang: str, currency: str) -> str | None:
    """The token as a plain decimal number, or None when it can mean two things."""
    spaces = token.count(" ")
    for mark in ("\u00a0", " ", "'"):
        if mark not in token:
            continue
        whole = re.split(r"[.,]", token)[0]
        if mark in re.sub(re.escape(whole), "", token, count=1) or not _grouped(whole, mark):
            return None  # groups after the decimal sign, or of a wrong length
        if mark == " " and spaces == 1 and not currency and whole == token:
            return None  # "2 100" may be two numbers
        token = token.replace(mark, "")
        if token.count(".") + token.count(",") > 1:
            return None
        return token.replace(",", ".")
    points, commas = token.count("."), token.count(",")
    if not points and not commas:
        return token
    if points and commas:
        decimal = max(".", ",", key=token.rfind)
        other = "," if decimal == "." else "."
        whole, _, rest = token.rpartition(decimal)
        if token.count(decimal) != 1 or not _grouped(whole, other):
            return None
        return f"{whole.replace(other, '')}.{rest}"
    mark = "." if points else ","
    if points + commas > 1:
        return token.replace(mark, "") if _grouped(token, mark) else None
    whole, rest = token.split(mark)
    if len(rest) != 3 or len(whole) > 3 or whole == "0":
        return f"{whole}.{rest}"
    if whole.startswith("0"):
        return None
    return whole + rest if _groups_with(mark, lang, currency) else None


def read_number(text: str, lang: str = "") -> Decimal:
    """`lang` is the language that the page declares. Raises TestDefect, which makes later checks not evaluable."""
    shown = " ".join(text.split())[:80]
    # Lines and table cells stay apart: "2" above "345,50" is not 2345.50.
    plain = re.sub(r" {2,}", " ", re.sub(r"[ ]*[\t\r\n\f\v]\s*", " | ", _plain(text)))
    found = _TOKEN.search(plain)
    if found is None:
        raise TestDefect(f"There is no number in {shown!r}")

    def unclear(why: str) -> TestDefect:
        return TestDefect(f"The number in {shown!r} is not clear: {why}")

    token, before, after = found.group(), plain[:found.start()], plain[found.end():]
    if len(token) > MAX_DIGITS:
        raise unclear("it is too long")
    lead = _BEFORE.search(before)
    assert lead is not None  # every part is optional
    currency = lead["currency"] or ""
    outside = before[: lead.start()]
    if (currency and currency[0].isalpha() and outside[-1:].isalnum()) or (not currency and not lead["sign"] and before[-1:].isalpha()):
        raise unclear("it is a part of a word")
    if re.match(r"\s?[:/xX×-]\s?\d|[A-Za-z]+\d|\^", after):
        raise unclear("it looks like a date, a range or a ratio")
    if re.search(r"(?<![A-Za-z])[.,']$", before):
        raise unclear("it starts in the middle")
    if _MAGNITUDE.match(after):
        raise unclear("it is shortened")
    tail = _AFTER.match(after)
    currency = currency or (tail["currency"] if tail else "")
    rest = after[tail.end():] if tail else after

    value = _value(token, lang, currency)
    if value is None:
        raise unclear("it can be read in more than one way")

    signs = [x for x in (lead["sign"], lead["inner"]) if x]
    if len(signs) > 1:
        raise unclear("it has two signs")
    negative = signs == ["-"]
    if negative:
        dash = before.rfind("-")
        attached = before[:dash][-1:].isalnum() and not (lead["inner"] and lead["currency"])  # SKU-123
        if attached or (before[dash + 1:][:1].isspace() and before[:dash].strip()):
            raise unclear("the dash may be a separator")
    if after.startswith("-") and not after[1:2].isalpha():
        if signs or not re.match(rf"-[ \u00a0]?(?:{_CURRENCY})?(?: \||$)", after):
            raise unclear("the dash may be a separator")
        negative = True  # 12.50- as accounting systems print it
    if outside.endswith("(") and not signs and rest.startswith(")"):
        # Accounting writes ($12.50) for a negative amount, but "Inbox (3)" and "Cart ($12.50)" are not negative.
        alone = outside == "(" and rest == ")"
        if alone and currency:
            negative = True
        elif currency or "." in value or re.search(rf"[-{_SIGNS}]\($", outside):
            raise unclear("the brackets may stand for a negative amount")
    return -Decimal(value) if negative else Decimal(value)
