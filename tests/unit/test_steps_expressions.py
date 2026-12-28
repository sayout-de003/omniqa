"""The language of the `expression` check, and reading numbers that were written for people."""

from decimal import Decimal

import pytest
from omniqa_contracts.expressions import InvalidExpression, NotEvaluable, parse_expression, to_number
from omniqa_worker.amounts import read_number
from omniqa_worker.errors import TestDefect


@pytest.mark.parametrize(("text", "values", "result"), [
    ("after == before - 1", {"after": "4", "before": "5"}, True),
    ("after == before - 1", {"after": "5", "before": "5"}, False),
    ("0.1 + 0.2 == 0.3", {}, True),
    ("a + b == c", {"a": "0.1", "b": "0.2", "c": "0.3"}, True),
    ("total == price * n", {"total": "59.970000000000006", "price": "19.99", "n": "3"}, True),  # a float in the answer
    ("total == price * n", {"total": "59.98", "price": "19.99", "n": "3"}, False),
    ("total / 3 * 3 == total", {"total": "10"}, True),
    ("a == b", {"a": "12345678901234567", "b": "12345678901234568"}, False),
    ("a < b", {"a": "12345678901234567", "b": "12345678901234568"}, True),
    ("round(x) == 3 and round(y, 2) == 1.01", {"x": "2.5", "y": "1.005"}, True),
    ("abs(a - b) <= 1 or not a > 0", {"a": "3", "b": "9"}, False),
    ("0 <= a <= max(b, 3, -1)", {"a": "3", "b": "2"}, True),
    ("min(a, b) == -2", {"a": "-2", "b": "1e3"}, True),
])
def test_arithmetic(text, values, result):
    assert parse_expression(text).evaluate(values) is result


@pytest.mark.parametrize("values", [{}, {"a": "x"}, {"a": ""}, {"a": "True"}, {"a": True}, {"a": None}, {"a": "nan"}, {"a": "inf"},
                                    {"a": "1e9999"}, {"a": "12,50"}, {"a": "5 EUR"}, {"a": "0"}])
def test_what_has_no_value_is_never_false(values):
    with pytest.raises(NotEvaluable):
        parse_expression("1 / a == 1 or 1 == 1").evaluate(values)


@pytest.mark.parametrize("text", [
    "", "a", "a + 1", "a = 1", "a == 'x'", "a.b == 1", "a[0] == 1", "__import__('os') == 1", "open(a) == 1", "(lambda: 1)() == 1",
    "a ** 9 == 1", "a % 2 == 0", "a // 2 == 0", "a is b", "a in b", "1 if a else 2", "(a == b) + 1 == 2", "not a", "a and b == 1",
    "True == 1", "0x10 == 16", "1e5 == a", "1_000 == a", "1j == a", "round(a, b) == 1", "round(a, 99) == 1", "round(a, ndigits=1) == 1",
    "min(a) == 1", "abs == 1", "[x for x in a] == 1", "a := 1", "(" * 200 + "1", "-" * 400 + "1 == 1", "a == 1 " + "+ 1" * 200,
    "f'{a}' == 1", "a == b; c == d", "{{vars.a}} == 1"])
def test_everything_else_is_refused(text):
    with pytest.raises(InvalidExpression):
        parse_expression(text)


def test_validation_names_what_is_missing():
    assert parse_expression("after == before - 1", known=["after", "before", "x"]).names == {"after", "before"}
    with pytest.raises(InvalidExpression, match="captures before"):
        parse_expression("after == before", known=["after"])
    assert to_number(" 7.50 ") == Decimal("7.5") and to_number(3) == 3 and to_number([1]) is None


@pytest.mark.parametrize(("text", "lang", "number"), [
    ("3 items", "", "3"), ("Total: 12.50", "", "12.50"), ("12,5 kg", "", "12.5"), ("$1,234.56", "", "1234.56"),
    ("1.234,56 €", "", "1234.56"), ("1\u202f234,56\u00a0€", "fr", "1234.56"), ("1 234,56 zł", "", "1234.56"),
    ("CHF 1'234.50", "de-CH", "1234.50"), ("CHF 1’234’567", "", "1234567"), ("₹12,34,567.80", "", "1234567.80"),
    ("1.234.567", "", "1234567"), ("$1,234", "", "1234"), ("1,234 users", "en-US", "1234"), ("1.234 Kunden", "de", "1234"),
    ("0.125", "", "0.125"), ("1234.567", "", "1234.567"), ("Order #1042", "", "1042"), ("USD12.50", "", "12.50"),
    ("-5", "", "-5"), ("Balance: -$5.00", "", "-5.00"), ("$-5.00", "", "-5.00"), ("\u22125,00 €", "", "-5.00"), ("Total -7", "", "-7"),
    ("12.50-", "", "-12.50"), ("($12.50)", "", "-12.50"), ("(12,50 €)", "", "-12.50"), ("Inbox (3)", "", "3"), ("+5", "", "5"),
    ("25.- CHF", "", "25"), ("10-day trial", "", "10"), ("15%", "", "15"), ("٣ عناصر", "ar", "3"), ("Qty\n2\n100", "", "2"),
    ("12.50 Kč", "", "12.50"), ("kr 99", "", "99"), ("1 of 7", "", "1"),
])
def test_numbers_for_people(text, lang, number):
    assert read_number(text, lang) == Decimal(number)


@pytest.mark.parametrize(("text", "lang"), [
    ("no number", ""), ("", ""), ("1,234", ""), ("1.234", ""), ("1.234", "en"), ("1,234", "de"), ("€1.234", ""), ("1.2.3", ""),
    ("28.12.2026", "de"), ("2026-12-28", ""), ("12:30", ""), ("3/5", ""), ("5 - 10", ""), ("10-20", ""), ("2 100", ""), ("1,23,45", ""),
    ("1,234.567,8", ""), ("10k", ""), ("1.5 million", ""), ("5M", ""), ("v2", ""), ("SKU-123", ""), ("A - 5", ""), ("Cart ($12.50)", ""),
    ("(12.50)", ""), ("1e5", ""), ("$.50", ""), ("5x3", ""), ("--5", ""), ("9" * 40, "")])
def test_an_ambiguous_number_gives_none(text, lang):
    with pytest.raises(TestDefect):
        read_number(text, lang)
