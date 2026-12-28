import pytest
from intelligence_fixtures import discovery, field, form
from omniqa.modules.missions import coverage, scoring
from omniqa.modules.missions.objectives import Known, match, personas_in
from omniqa.modules.missions.presets import BY_KEY, PRESETS, STRATEGIES
from omniqa.modules.missions.techniques import Idea, all_ideas, combinations, variations
from omniqa.modules.missions.workflows import main_workflows
from omniqa.modules.scenarios.build import check, go, spec
from omniqa.modules.scenarios.generators import Facts
from omniqa.modules.test_design.review import review
from omniqa_contracts.discovery import PageState
from omniqa_contracts.enums import TestCategory
from omniqa_contracts.quality import Persona

BASE = "https://shop.example.com"
FEATURES = [Known("f1", "area.order", "Orders"), Known("f2", "area.order.create", "Create order", "f1"),
            Known("f3", "area.report", "Reports", texts=("Yearly turnover",)), Known("f4", "area.payment", "Payments")]


# ---------------------------------------------------------------- objectives
def test_an_objective_is_linked_to_features_and_says_why():
    s = match("Check that orders can be cancelled", FEATURES)
    assert s.weights == {"f1": 1.0, "f2": 1.0} and {x["id"] for x in s.matches} == {"f1", "f2"}
    assert all("“orders”" in x["reason"] for x in s.matches) and "Orders" in s.explanation


def test_a_verb_chooses_a_capability_and_brings_its_area_along():
    assert match("Try to create an order", FEATURES).weights == {"f2": 1.0, "f1": 0.5}


def test_words_on_pages_and_related_words_are_used_when_no_name_matches():
    assert set(match("Is the turnover right?", FEATURES).weights) == {"f3"}
    s = match("Look for wrong refunds", FEATURES)
    assert set(s.weights) == {"f4"} and "related" in s.matches[0]["reason"]


def test_an_objective_that_matches_nothing_says_so_and_falls_back():
    s = match("Juggle zebras", FEATURES)
    assert not s.weights and s.dump()["fallback"] and "zebras" in s.explanation and "order of risk" in s.explanation


def test_features_chosen_by_hand_win_and_presets_can_mean_everything():
    assert match("Look at the reports", FEATURES, chosen=["f1"]).weights == {"f1": 1.0, "f2": 1.0}
    assert match("Look at the reports", FEATURES, search=[]).weights == {}


def test_presets_are_complete():
    assert len(BY_KEY) == len(PRESETS)
    for p in PRESETS:
        assert set(p["strategies"]) <= set(STRATEGIES) and set(p["personas"]) <= {str(x) for x in Persona}
    assert personas_in("Order as an impatient person on a phone") == ["impatient", "mobile"]


# ---------------------------------------------------------------- ideas
def ideas(bundle=None, personas=tuple(str(p) for p in Persona)):
    return list(all_ideas(Facts(bundle or discovery()), list(STRATEGIES), list(personas)))


def test_every_idea_is_a_scenario_that_can_prove_something():
    found = ideas()
    assert len({i.spec.key for i in found}) == len(found) > 10
    for i in found:
        assert review(i.spec) == [], i.spec.key
        assert i.spec.key.startswith("mission.") and i.expect and i.doubt and i.why and i.spec.technique == i.technique
        assert not any(a.oracle == "specified" for s in i.spec.steps for a in s.assertions), i.spec.key  # nobody specified this
    assert {"back_after_submit", "reload_midway", "abandon_then_complete", "second_tab", "two_visitors", "signed_out_midway",
            "persona_impatient", "persona_mobile"} <= {i.technique for i in found}


def test_preparation_is_marked_so_that_it_cannot_become_a_finding():
    idea = next(i for i in ideas() if i.technique == "back_after_submit")
    sent = next(s for s in idea.spec.steps if s.title.startswith("Submit"))
    assert sent.setup and not idea.spec.steps[-1].setup


def test_forms_that_reach_people_are_left_alone():
    page = PageState(key="c", url=f"{BASE}/support", route="/support", roles=["guest"], status=200,
                     forms=[form("ask", "create", [field("name", required=True)], "Send")])
    assert main_workflows(Facts(discovery(pages=[page]))) == []


def test_features_that_share_data_are_combined():
    orders = [
        PageState(key="orders", url=f"{BASE}/orders", route="/orders", heading="Orders", roles=["member"], status=200),
        PageState(key="order", url=f"{BASE}/orders/new", route="/orders/new", heading="New order", roles=["member"], status=200, forms=[
            form("order", "create", [field("reference"), field("gadget", kind="select", input_type=None, options=["Lamp"])])])]
    flows = main_workflows(Facts(discovery(pages=[*discovery().pages, *orders])))
    found = {i.technique: i for i in combinations(flows)}
    assert "area.order" in found["use_new_record"].feature_keys and "area.gadget" in found["use_new_record"].feature_keys
    assert "side_by_side" in found


def test_variations_change_the_conditions_once_only():
    facts = Facts(discovery())
    first = next(i for i in ideas() if i.technique == "reload_midway")
    found = list(variations(facts, first.spec, first.subject, first.feature_keys))
    assert {i.technique for i in found} == {"vary_mobile", "vary_role"}
    assert next(i for i in found if i.technique == "vary_role").spec.user_role == "admin"
    assert list(variations(facts, found[0].spec, first.subject, first.feature_keys)) == []


# ---------------------------------------------------------------- scoring
def idea(n, subject="s", technique="t", impact=0.8, feature="area.a"):
    s = spec(f"mission.{technique}.{n}", "x", TestCategory.EXPLORATORY, [go("/", check("no_server_error", "ok", "universal"))])
    return Idea("unusual_path", technique, subject, "It holds", "It may not", "Because", (feature,), s, impact)


def test_what_was_tried_on_the_same_code_waits():
    def after(memory):
        return scoring.score(idea(1), scoring.Signals(risk={"area.a": 0.7}, memory={("s", "t"): memory} if memory else {}))

    new, other_code, same_code = after(None), after(scoring.Memory(2, "held", False)), after(scoring.Memory(2, "held", True))
    assert new > other_code > same_code
    assert after(scoring.Memory(2, "suspicious", True)) > other_code


def test_earlier_rounds_and_risk_change_the_order_and_leave_a_reason():
    plain = scoring.Signals(risk={"area.a": 0.5})
    base = scoring.score(idea(1), plain)
    assert scoring.score(idea(1), scoring.Signals(risk={"area.a": 0.5}, suspicious_subjects={"s"})) > base
    assert scoring.score(idea(1), scoring.Signals(risk={"area.a": 0.5}, blocked_subjects={"s"})) < base
    i = idea(1)
    assert scoring.score(i, scoring.Signals(risk={"area.a": 0.9}, risk_reasons={"area.a": ["It depends on changed files"]})) > base
    assert i.reasons[0] == "It depends on changed files"


def test_a_round_is_spread_over_subjects_and_stops_at_what_is_not_worth_it():
    signals = scoring.Signals(risk={"area.a": 0.7}, memory={("old", "t"): scoring.Memory(50, "held", True)})
    pool = [idea(1), idea(2), idea(3), idea(4, "other", impact=0.7), idea(5, "old", impact=0.2)]
    assert "mission.t.4" in {i.spec.key for _, i in scoring.pick(pool, signals, 2)}
    assert len(scoring.pick(pool, signals, 10)) == 4
    assert scoring.pick(pool, signals, 3) == scoring.pick(list(reversed(pool)), signals, 3)
    assert scoring.combine(0.5, 0.5) == 0.75 and scoring.combine(1, 0.3) == 1


# ---------------------------------------------------------------- coverage
def test_coverage_names_what_was_and_was_not_tried():
    facts = Facts(discovery())
    w, = main_workflows(facts)
    steps = [*w.open(), *w.fill(), w.send()]
    s = spec("mission.x", "x", TestCategory.WORKFLOW, steps, rule_keys=["r1"])
    urls = [None] + [w.page.url] * (len(steps) - 2) + [f"{BASE}/gadgets"]
    result = {"steps": [{"index": n, "status": "passed", "url": u} for n, u in enumerate(urls)]}
    rules = {"r1": "A name is unique", "r2": "A price is positive"}
    c = coverage.measure(facts, [w], rules, [(s, result)])
    assert (c["pages"]["total"], c["pages"]["tried"]) == (4, 2) and "/login" in c["pages"]["not_tried"]
    assert c["workflows"]["tried"] == 1 and c["workflows"]["not_tried"] == []
    assert c["rules"]["not_tried"] == ["A price is positive"]
    assert 0 < c["controls"]["tried"] < c["controls"]["total"]
    nothing = coverage.measure(facts, [w], rules, [])
    assert all(nothing[k]["tried"] == 0 for k in ("pages", "controls", "rules", "transitions", "workflows"))


def test_steps_that_were_skipped_covered_nothing():
    facts = Facts(discovery())
    w, = main_workflows(facts)
    s = spec("mission.x", "x", TestCategory.WORKFLOW, [*w.open(), *w.fill(), w.send()])
    result = {"steps": [{"index": 0, "status": "passed"}, {"index": 1, "status": "failed", "url": w.page.url}]
              + [{"index": n, "status": "skipped"} for n in range(2, len(s.steps))]}
    c = coverage.measure(facts, [w], {}, [(s, result)])
    assert c["pages"]["tried"] == 1 and c["controls"]["tried"] == 0 and c["workflows"]["tried"] == 0


# ---------------------------------------------------------------- the model
@pytest.mark.parametrize("persona", ["none", "mobile"])
def test_what_a_model_proposes_stays_a_heuristic(persona):
    from omniqa.modules.missions.agent import ProposedIdea, _as_idea
    from omniqa.modules.scenarios.proposals import Inventory

    inventory = Inventory(Facts(discovery()))
    page = next(p["id"] for p in inventory.context["pages"] if p["route"] == "/gadgets")
    x = ProposedIdea.model_validate({
        "expectation": "The list opens again", "doubt": "The second visit may fail", "reason": "Nobody tried", "technique": "repetition",
        "persona": persona, "answers": "", "rules": [], "scenario": {
            "slug": "twice", "title": "Open the list twice", "objective": "o", "category": "workflow", "risk": "high", "role": "member",
            "changes_data": False, "deletes_data": False,
            "steps": [{"title": "Open", "action": "open_page", "ref": page, "value": ""}, {"title": "Again", "action": "reload", "ref": "", "value": ""}],
            "checks": [{"after_step": 1, "kind": "no_server_error", "ref": "", "value": ""}, {"after_step": 1, "kind": "text_visible", "ref": "", "value": "Gadgets"}]}})
    s = _as_idea(inventory.build(x.scenario), x, ["r1"])
    assert {a.oracle for step in s.steps for a in step.assertions} == {"heuristic"}
    assert s.key.startswith("mission.") and s.rule_keys == ["r1"] and s.persona == (None if persona == "none" else "mobile")
    assert review(s) == []
