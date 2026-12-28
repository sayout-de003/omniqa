from types import SimpleNamespace

import pytest
from omniqa_contracts.discovery import ObservedRequest
from omniqa_worker.api_engine_graphql import find_graphql, is_graphql, schema_of
from omniqa_worker.browser.explore import plan_of
from omniqa_worker.browser.keyboard import Walk
from omniqa_worker.browser.ranking import Candidate, Plan, factors, score
from omniqa_worker.errors import TestDefect as Refused
from omniqa_worker.http_client import HttpClient, HttpResult


def best(plan, *candidates):
    return max(candidates, key=lambda c: score(c, plan)).route


NEAR, FAR = Candidate("goto", "/help"), Candidate("goto", "/orders/{id}/edit", depth=4)


def test_a_risk_run_prefers_the_risky_area_however_deep():
    assert best(Plan(), NEAR, FAR) == "/help"
    for mode in ("risk", "regression", "post_deploy"):
        assert best(Plan(mode, priority_routes={"/orders": 1.0}), NEAR, FAR) == FAR.route
    assert best(Plan("autonomous", priority_routes={"/orders": 1.0}), NEAR, FAR) == "/help"


def test_after_a_deployment_new_pages_come_first():
    plan = Plan("post_deploy", known_routes=frozenset({"/help"}))
    assert "new_route" in factors(FAR, plan) and best(plan, NEAR, FAR) == FAR.route
    assert "new_route" not in factors(FAR, Plan("post_deploy"))  # nothing known yet: every page would be new


def test_repeated_pages_wait():
    assert score(Candidate("goto", "/a", siblings=5), Plan()) < score(Candidate("goto", "/a"), Plan())
    assert score(Candidate("goto", "/a", route_seen=True), Plan()) < score(Candidate("goto", "/a"), Plan())


def test_guided_and_targeted_limits():
    guided, targeted = Plan("guided", ("/orders",)), Plan("targeted", ("/orders",))
    assert guided.expands("/orders") and not guided.expands("/orders/{id}") and guided.opens("/help")
    assert targeted.expands("/orders/{id}") and not targeted.opens("/help") and not targeted.opens("/orders-old")


def test_plan_from_the_job():
    job = SimpleNamespace(mode="targeted", base_url="https://shop.example.com", focus_urls=["/orders/42"], focus_routes=["/carts"],
                          priority_routes={}, known_routes=[])
    assert set(plan_of(job).focus_routes) == {"/carts", "/orders/{id}"}
    for change in ({"mode": "psychic"}, {"focus_urls": []}):
        with pytest.raises(Refused):
            plan_of(SimpleNamespace(**vars(job) | change))


def result(status=200, body="", method="POST"):
    return HttpResult(method, "https://shop.example.com/graphql", status, {}, body, 1.0)


@pytest.mark.parametrize(("status", "body", "expected"), [
    (200, '{"data": {"__typename": "Query"}}', True), (400, '{"errors": [{"message": "Must provide query string."}]}', True),
    (400, "GET query missing.", True), (200, "<html><title>App</title>query", False), (404, '{"errors": [1]}', False),
    (200, '{"data": {"items": []}}', False), (200, '["query"]', False), (500, '{"errors": [1]}', False)])
def test_graphql_is_recognised_by_its_answer(status, body, expected):
    assert is_graphql(result(status, body)) is expected


def test_schema_of_answers():
    assert schema_of(result(body='{"data": {"__schema": {"queryType": {"name": "Q"}, "types": []}}}'))["queryType"] == {"name": "Q"}
    assert schema_of(result(body='{"errors": [{"message": "introspection is off"}]}')) is None and schema_of(result(body="no json")) is None


def test_guesses_are_asked_with_get_only(monkeypatch):
    sent = []

    def fetch(self, client, method, url, **kw):
        sent.append((method, url.rsplit("example.com")[-1]))
        return result(404)

    monkeypatch.setattr(HttpClient, "__init__", lambda self, *a: None)
    monkeypatch.setattr(HttpClient, "client", lambda self, *a: __import__("contextlib").nullcontext())
    monkeypatch.setattr(HttpClient, "fetch", fetch)
    ctx = SimpleNamespace(input=SimpleNamespace(base_url="https://shop.example.com/app", graphql_url=None), check_cancelled=lambda: None,
                          event=lambda *a, **k: None)
    assert find_graphql(ctx, []) == (None, None) and {m for m, _ in sent} == {"GET"}
    sent.clear()
    seen = [ObservedRequest(method="POST", url="https://shop.example.com/v2/graphql?op=A", route="/v2/graphql", status=200, page_key="p", role="guest",
                            resource_type="fetch")]
    assert find_graphql(ctx, seen) == (None, "https://shop.example.com/v2/graphql") and {m for m, _ in sent} == {"POST"}


def control(i, tabbable=True, group=None, interactive=True):
    return {"i": i, "tabbable": tabbable, "group": group, "interactive": interactive, "say": str(i)}


def walk(controls, *stops):
    return Walk(controls, [None if s is None else {"i": s} for s in stops])


def test_keyboard_walk():
    w = walk([control(0), control(1), control(2, tabbable=False), control(3, group="radio:a"), control(4, tabbable=False, group="radio:a")], 0, 3, None)
    unreached, never = w.missed()
    assert [c["i"] for c in unreached] == [1] and [c["i"] for c in never] == [2]
    assert w.loop() == []
    assert walk([], 0, 1, 2, 1, 2, 1, 2).loop() == [1, 2]
    assert walk([], 0, 1, None, 0, 1, None, 0, 1, None).loop() == []  # leaving the page is no trap
