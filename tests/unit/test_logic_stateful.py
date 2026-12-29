"""Generated API sequences against a real application on this machine: every logic error is found and the correct one stays clean."""

from random import Random

import pytest
from logic_fixtures import AUTH, FAULTS, PEOPLE, RULES, WAREHOUSE, Warehouse, lab
from omniqa.modules.scenarios.generators import Facts
from omniqa.modules.test_design import stateful
from omniqa.modules.test_design.model import Api, Known
from omniqa.modules.test_design.review import review
from omniqa_contracts.discovery import DiscoveryBundle
from omniqa_contracts.enums import Autonomy
from omniqa_contracts.protocol import ExecuteScenarioInput
from omniqa_contracts.quality import ApiAction, StatefulInput
from omniqa_contracts.scenario import ScenarioSpec
from omniqa_worker.api_engine import ApiRunner
from omniqa_worker.errors import DeadlineExceeded, JobCancelled, PolicyBlocked
from omniqa_worker.logic import handler
from omniqa_worker.logic.plan import Call, Planner, simpler, without
from omniqa_worker.logic.values import Values, broken, fill, from_pattern, merge
from omniqa_worker.runtime import HANDLERS

NEEDED = {  # only what the error takes, so that a few dozen sequences are certain to meet it
    "cancel_shipped": ("create", "read", "confirm", "ship", "cancel"), "oversell": ("create", "read"), "total": ("create", "read"),
    "owner": ("create", "read"), "cancel_twice": ("create", "read", "cancel"), "crash": ("create", "read", "confirm")}


def rules(*names, binding=True):
    return [Known(f"r.{n}", RULES[n], binding, n) for n in names or RULES]


def model(base="http://app.test", document=WAREHOUSE, known=None, roles=PEOPLE, may_delete=True):
    bundle = DiscoveryBundle(base_url=base, openapi=document, login_ok=dict.fromkeys(roles, True))
    return stateful.build(Api(Facts(bundle, []), may_delete=may_delete), rules() if known is None else known, base_url=base, api_auth=AUTH, seed=7)


def execute(place, spec):
    return ApiRunner(place.make(ExecuteScenarioInput(base_url=place.base, api_auth=AUTH, scenario=spec, scenario_execution_id="e"))).run()


def test_the_model_connects_the_operations_by_the_ids_they_give():
    task, left_out = model()
    by = {a.name: a for a in task.actions}
    assert left_out == []
    assert by["create order"].fixed_body == {"product_id": "{product_id}"} and by["create order"].needs == ["product_id"]
    assert by["create order"].gives == {"order_id": "id"} and by["create order"].json_schema["properties"]["quantity"]["minimum"] == 1
    assert by["POST /orders/{id}/ship"].path == "/orders/{order_id}/ship" and by["read order"].reads == "order"
    assert by["read order as ben"].role == "ben" and by["read order"].role == "ann"
    assert "read product as ben" not in by  # no rule says that products belong to someone


def test_what_must_not_be_called_is_left_out_with_the_reason():
    paths = {**WAREHOUSE["paths"], "/orders/{id}/refund": {"post": {"responses": {"200": {}}}}, "/orders/{id}/notify": {"post": {"responses": {"200": {}}}}}
    task, left_out = model(document={**WAREHOUSE, "paths": paths}, may_delete=False)
    assert not any("refund" in a.path or "notify" in a.path or a.method == "DELETE" for a in task.actions)
    text = " ".join(left_out)
    assert "move money" in text and "send a message" in text and "not allow deleting" in text
    task, left_out = model(roles=())
    assert task is None and "no test account" in left_out[0]


@pytest.mark.parametrize("fault", FAULTS)
def test_every_logic_error_is_found_and_becomes_a_scenario_that_shows_it(fault):
    rule = FAULTS[fault]
    with lab(Warehouse(fault)) as broken_place, lab(Warehouse()) as fine_place:
        task, _ = model(broken_place.base, known=rules(rule) if rule else [])
        task.actions = [a for a in task.actions if any(w in a.name for w in NEEDED[fault])]
        task.max_examples = 80
        ctx = broken_place.make(task)
        result = handler.run(ctx)
        assert [v["rule_key"] for v in result["violations"]] == [f"r.{rule}" if rule else None], result["notes"]
        assert ctx.uploads[0]["exchanges"]
        spec = handler.Violation.model_validate(result["violations"][0]).scenario
        assert review(spec) == [] and spec.mutates_state and spec.technique
        assert len(spec.steps) <= 16
        shown = execute(broken_place, spec)
        assert shown.status == "failed", shown.summary
        repaired = execute(fine_place, spec)
        assert repaired.status == "passed", (repaired.summary, [(s.title, s.setup, s.do.model_dump(exclude_defaults=True)) for s in spec.steps])


def test_a_correct_application_gives_no_violation():
    app = Warehouse()
    with lab(app) as place:
        task, _ = model(place.base)
        task.max_examples = 40
        result = handler.run(place.make(task))
        assert result["violations"] == [], result["violations"]
        assert result["sequences"] == 40 and result["requests"] > 200
        assert {f"r.{n}" for n in ("states", "stock", "total", "owner")} <= set(result["invariants_checked"])
        assert ["order", "draft", "confirmed"] in [list(t) for t in result["transitions_seen"]]
        assert not app.products and not app.orders  # it removed what it had created


def test_a_rule_that_nobody_confirmed_gives_only_a_hint():
    with lab(Warehouse("total")) as place:
        task, _ = model(place.base, known=rules("total", binding=False))
        spec = handler.Violation.model_validate(handler.run(place.make(task))["violations"][0]).scenario
        assert {a.oracle for s in spec.steps for a in s.assertions} <= {"heuristic", "universal"}


@pytest.mark.parametrize("policy", [{"autonomy": Autonomy.OBSERVE}, {"is_production": True}])
def test_observe_mode_and_production_are_refused_before_any_request(policy):
    app = Warehouse()
    with lab(app, **policy) as place, pytest.raises(PolicyBlocked):
        handler.run(place.make(model(place.base)[0]))
    assert app.log == []


def test_cancelling_stops_before_the_next_request():
    app = Warehouse()

    def check():
        if len(app.log) > 20:
            raise JobCancelled("The run was cancelled")

    with lab(app) as place:
        ctx = place.make(model(place.base)[0])
        ctx.check_cancelled = check
        with pytest.raises(JobCancelled):
            handler.run(ctx)
    assert len(app.log) <= 23  # one more, or two at the same moment


def test_a_job_that_runs_out_of_time_keeps_what_it_found():
    app = Warehouse("total")
    with lab(app) as place:
        ctx = place.make(model(place.base)[0])

        def check():
            if ctx.uploads:
                raise DeadlineExceeded("The job reached its limit")

        ctx.check_cancelled = check
        result = handler.run(ctx)
    assert len(result["violations"]) == 1 and any("time of the job" in n for n in result["notes"])


def test_the_worker_refuses_what_a_plan_should_not_hold():
    actions = [ApiAction(name=p, method=m, path=p) for m, p in (
        ("POST", "/orders/{id}/refund"), ("POST", "/invites"), ("DELETE", "/orders/{id}"), ("POST", "/orders/{id}/remove"), ("POST", "/orders"), ("GET", "/payments"))]
    kept, notes = handler.allowed(actions, may_delete=False)
    assert [a.path for a in kept] == ["/orders", "/payments"] and len(notes) == 4
    app = Warehouse()
    with lab(app) as place, pytest.raises(PolicyBlocked):
        handler.run(place.make(StatefulInput(base_url=place.base, actions=actions[:2])))
    assert app.log == []


def test_the_handler_is_registered():
    assert "logic.stateful" in HANDLERS


# ---------------------------------------------------------------- plans and values
def test_one_seed_gives_one_plan_and_records_exist_before_they_are_used():
    def plans():
        planner = Planner(model()[0])
        return [planner.sequence(i) for i in range(30)]

    first = plans()
    assert first == plans()
    for plan in first:
        seen = set()
        for c in plan:
            assert set(c.refs.values()) <= seen and set(c.refs) >= set(c.action.needs)
            seen.add(c.uid)


def test_an_action_whose_record_nothing_creates_is_not_planned():
    planner = Planner(StatefulInput(base_url="http://a.test", actions=[
        ApiAction(name="a", method="POST", path="/a/{x_id}", needs=["x_id"]), ApiAction(name="b", method="POST", path="/b")]))
    assert [a.name for a in planner.actions] == ["b"]


def test_shortening_keeps_the_last_call_and_what_it_needs():
    make, use = ApiAction(name="make", method="POST", path="/a", gives={"a_id": "id"}), ApiAction(name="use", method="POST", path="/a/{a_id}", needs=["a_id"])
    plan = [Call(0, make), Call(1, make), Call(2, use, refs={"a_id": 1}), Call(3, use, {"note": "x"}, {"a_id": 0}, "together")]
    assert [c.uid for c in without(plan, 1)] == [0, 3]
    shorter = simpler(plan)
    assert all(p[-1].uid == 3 for p in shorter) and not any(0 not in {c.uid for c in p} for p in shorter)
    assert any(p[-1].twice == "" for p in shorter) and any(p[-1].body == {} for p in shorter)


@pytest.mark.parametrize(("schema", "valid"), [
    ({"type": "integer", "minimum": 3, "maximum": 5}, lambda v: v in (3, 4, 5)),
    ({"type": "integer", "exclusiveMinimum": 0, "maximum": 2}, lambda v: v in (1, 2)),
    ({"type": "number", "minimum": 0, "exclusiveMinimum": True, "maximum": 1}, lambda v: 0 < v <= 1),
    ({"enum": ["a", "b"]}, lambda v: v in ("a", "b")), ({"const": 4}, lambda v: v == 4),
    ({"anyOf": [{"type": "null"}, {"type": "boolean"}]}, lambda v: isinstance(v, bool)),
    ({"type": "string", "maxLength": 4}, lambda v: len(v) <= 4), ({"type": "string", "format": "email"}, lambda v: "@example.com" in v),
    ({"type": "array", "minItems": 2, "items": {"type": "integer"}}, lambda v: len(v) >= 2)])
def test_generated_values_fit_their_schema(schema, valid):
    values = Values(Random(1))
    assert all(valid(values.make(schema)) for _ in range(50))


def test_patterns_references_and_broken_bodies():
    assert from_pattern(r"^[A-Z]{3}-\d{4}$", Random(2)) and from_pattern(r"(?=x)y", Random(2)) is None
    assert fill({"id": "{a_id}", "text": "no {a_id} {{unique}}"}, {"a_id": 5}) == {"id": 5, "text": "no 5 {{unique}}"}
    assert merge({"items": [{"quantity": 3}], "n": 1}, {"items": [{"product_id": "{p}"}]}) == {"items": [{"quantity": 3, "product_id": "{p}"}], "n": 1}
    schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer", "minimum": 1}, "id": {"type": "integer"}}}
    found = [broken(schema, {"n": 2, "id": 9}, {"id"}, Random(i)) for i in range(60)]
    assert all(b["id"] == 9 for b in found) and {b.get("n", "gone") for b in found} == {"gone", None, 0}


def test_an_application_that_is_down_is_not_a_violation():
    app = Warehouse()
    app.route = lambda *a: (503, {})
    with lab(app) as place:
        task, _ = model(place.base)
        ctx = place.make(task)
        with pytest.raises(handler.EnvironmentFailure):
            handler.run(ctx)
        assert ctx.uploads == []


def test_a_record_that_is_only_needed_gets_a_second_body():
    small, full = {"name": "Box"}, {"name": "Box", "sku": "{{unique}}", "price": 2, "stock": 3}

    def spec(otherwise):
        return ScenarioSpec.model_validate({"key": "k", "title": "T", "category": "functional", "adapter": "api", "user_role": "ann", "mutates_state": True, "steps": [
            {"title": "Create", "setup": True, "do": {"action": "http_request", "method": "POST", "url": "/products", "auth_role": "ann", "json_body": small,
                                                      "otherwise": otherwise},
             "assertions": [{"kind": "http_status", "op": "lt", "number": 400}]}]})

    with lab(Warehouse()) as place:
        assert execute(place, spec(full)).status == "passed"
        assert execute(place, spec(None)).status == "blocked"
        assert execute(place, spec({"name": ""})).status == "blocked"
