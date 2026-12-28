from omniqa.modules.ux import ai
from omniqa.modules.ux.walkthrough import QUESTIONS, flows, keep_answers
from omniqa_contracts.discovery import DiscoveryBundle, FormInfo, PageState, Transition
from omniqa_contracts.quality import UxInteraction
from omniqa_contracts.scenario import Target
from ux_fixtures import field, link, screen, submit, text

BASE = "https://shop.example.com"


def page(key, route, heading, purpose=None, send="Save", roles=("guest",)):
    from intelligence_fixtures import form

    forms: list[FormInfo] = [form(key, purpose, [], send)] if purpose else []
    return PageState(key=key, url=BASE + route, route=route, heading=heading, roles=list(roles), status=200, forms=forms)


def go(a, b, name, role="guest"):
    return Transition(from_key=a, to_key=b, role=role, action=f"click {name}", target=Target(role="link", name=name))


def shop(name="Create an account"):
    bundle = DiscoveryBundle(base_url=BASE, pages=[page("home", "/", "Welcome"), page("join", "/join", "Create your account", "register", "Create account")],
                             transitions=[go("home", "join", name)])
    return bundle, [screen("/", link("e1", name, "/join")), screen("/join", field("e1", "Email", required=True), submit("e2", "Create account"))]


def answers(flow, step):
    return {a["question"]: a["answer"] for a in flow.steps[step].answers}


def test_measurement_answers_what_it_can_and_leaves_the_rest_open():
    (flow,) = flows(*shop())
    assert (flow.key, flow.reached, len(flow.steps)) == ("sign_up:/join", True, 2)
    assert answers(flow, 0) == {"goal": "unknown", "notice": "yes", "understand": "yes", "progress": "yes"}
    assert answers(flow, 1) == {"goal": "unknown", "notice": "yes", "understand": "yes", "progress": "unknown"}
    assert all(tuple(a["question"] for a in s.answers) == QUESTIONS and all(a["basis"] for a in s.answers) for s in flow.steps)


def test_a_vague_or_hidden_control_is_answered_with_no():
    (flow,) = flows(*shop("Click here"))
    assert answers(flow, 0)["understand"] == "no"
    bundle, screens = shop()
    screens[0].capture.elements[0].visible = False
    assert answers(flows(bundle, screens)[0], 0)["notice"] == "no"


def test_a_form_that_says_nothing_shows_no_progress():
    bundle, screens = shop()
    screens[1].capture.interactions.append(UxInteraction(kind="empty_submit", ref="e2", outcome="silent"))
    assert answers(flows(bundle, screens)[0], 1)["progress"] == "no"


def test_pages_that_were_not_captured_stay_unknown():
    bundle, _ = shop()
    (flow,) = flows(bundle, [])
    assert {a["answer"] for s in flow.steps for a in s.answers if a["question"] != "progress"} == {"unknown"}


def test_the_three_kinds_of_workflow_are_found_once_each():
    pages = [page("home", "/", "Welcome", roles=["member"]), page("a", "/notes/new", "New note", "create", roles=["member"]),
             page("b", "/tags/new", "New tag", "create", roles=["member"]), page("c", "/checkout", "Checkout", "create", "Pay now", roles=["member"]),
             page("in", "/login", "Sign in", "login")]
    found = flows(DiscoveryBundle(base_url=BASE, pages=pages, transitions=[go("home", "a", "New note", "member")]), [])
    assert [(f.key, f.reached, f.role) for f in found] == [("first_record:/notes/new", True, "member"), ("checkout:/checkout", False, "member")]


def test_only_a_real_change_of_the_screens_asks_for_a_new_review():
    bundle, screens = shop()
    first = flows(bundle, screens)[0].content_hash
    screens[0].capture.elements.append(text("e9", "Order 5", group="li-3"))
    screens[0].capture.elements[0].box = (30, 120, 120, 40)
    assert flows(bundle, screens)[0].content_hash == first
    screens[1].capture.elements[1].name = "Join"
    assert flows(bundle, screens)[0].content_hash != first


def test_earlier_answers_of_the_model_never_replace_a_measurement():
    (flow,) = flows(*shop())
    old = flow.dump()
    said = [[{**a, "answer": "no", "by": "model"} for a in s["answers"]] for s in old]
    (again,) = flows(*shop())
    keep_answers(again, [{"answers": a} for a in said])
    assert answers(again, 0) == {"goal": "no", "notice": "yes", "understand": "yes", "progress": "yes"}


def reply(**kw):
    from omniqa.agents.contracts import UxReview

    return UxReview.model_validate({"answers": [], "concerns": []} | kw)


def concern(*refs, title="The fee is not named"):
    return {"title": title, "criterion": "visibility_of_status", "refs": list(refs), "detail": "d", "suggestion": "s", "confidence": "medium"}


def test_what_the_model_says_must_refer_to_something_that_exists():
    (flow,) = flows(*shop())
    s = flow.steps[1].screen
    real = {f"s1.{ref}": (s, e) for ref, e in s.by_ref.items()}
    ai._fill(flow, reply(answers=[
        {"step": 2, "question": "goal", "answer": "yes", "reason": "Wants an account.", "refs": ["s1.e2"]},
        {"step": 2, "question": "progress", "answer": "yes", "reason": "Invented.", "refs": ["s1.e99"]},
        {"step": 2, "question": "notice", "answer": "no", "reason": "Disagrees with the measurement.", "refs": ["s1.e2"]},
        {"step": 7, "question": "goal", "answer": "yes", "reason": "No such step.", "refs": []}]), {1: "s1"}, real)
    assert answers(flow, 1) == {"goal": "yes", "notice": "yes", "understand": "yes", "progress": "unknown"}
    assert [a["by"] for a in flow.steps[1].answers] == ["model", "measurement", "measurement", "measurement"]
    kept = ai._concerns(flow, reply(concerns=[concern("s1.e99"), concern("s1.e1", "s4.e1"), concern("s1.e2", title="Known")]), real, {("/join", "e2")})
    assert [(c.observation.title, [e["ref"] for e in c.details["elements"]]) for c in kept] == [("The fee is not named", ["e1"])]
    assert kept[0].observation.evidence_level == "ai_interpretation"
