"""What may be said about a saved record, and about a form that was sent."""

from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")
from omniqa_worker.browser import records  # noqa: E402
from omniqa_worker.browser.records import Before, Found, record_absent, record_found, same_field, submitted  # noqa: E402


def test_a_missing_record_is_claimed_only_with_proof():
    assert record_found(Found(where="search"))[0] is True
    assert record_found(Found(shows_field=True, complete=True))[0] is False
    assert record_found(Found(shows_field=False, complete=True))[0] is None
    assert record_found(Found(shows_field=True, complete=False))[0] is None


def test_absence_means_something_only_after_presence():
    assert record_absent(Found(where="list"))[0] is False
    assert record_absent(Found(seen_in_list=True))[0] is True
    assert record_absent(Found())[0] is None


def test_similar_headers_are_not_the_same_field():
    assert same_field("Title", "title", "Title") and same_field("Due date", "dueDate", "") and same_field("Item name", "x", "Item name")
    assert not same_field("Customer name", "name", "Name") and not same_field("", "title", "Title")


@pytest.mark.parametrize(("page", "requests", "still", "form", "expected"), [
    ({"marked": ["Email"]}, [], True, {}, False),
    ({}, [], True, {"stopped": "Name: required"}, False),
    ({"bad": ["Name is required"]}, [("POST", 200, "document")], True, {}, False),
    ({"bad": ["Fields with * are required"]}, [("POST", 303, "document")], True, {}, True),  # it was there before
    ({"good": ["Item saved"]}, [("POST", 200, "document")], True, {}, True),
    ({}, [("POST", 422, "fetch")], True, {}, False),
    ({}, [("POST", 201, "fetch")], True, {}, True),
    ({}, [("POST", 303, "document")], False, {}, True),
    ({}, [("POST", 200, "document")], True, {}, None),
    ({}, [], True, {}, None)])
def test_was_the_form_accepted(monkeypatch, page, requests, still, form, expected):
    control = SimpleNamespace(evaluate=lambda _js: {"stopped": None, "empty": False} | form)
    monkeypatch.setattr(records, "matches", lambda *_: control if still else None)
    s = SimpleNamespace(
        page=SimpleNamespace(url="https://a.test/items/new", evaluate=lambda _js: {"marked": [], "bad": [], "good": []} | page),
        requests=[{"method": m, "status": code, "resource_type": kind} for m, code, kind in requests])
    before = Before("https://a.test/items/new", 0, frozenset({"Fields with * are required"}))
    assert submitted(s, None, before)[0] is expected
