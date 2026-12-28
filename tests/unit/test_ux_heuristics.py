"""Each rule with a screen that has the problem and a similar one that does not. The second kind matters as much."""

import pytest
from omniqa.modules.ux.heuristics import RULES, review
from omniqa.modules.ux.screens import is_loud, ratio
from omniqa.modules.ux.service import observation
from omniqa_contracts.quality import UxInteraction, UxMessage
from ux_fixtures import PLAIN, el, field, link, loud, nav, screen, submit, text

BACK = link("e90", "Back to the start", "/")
LONG = "Words that a person reads on this page. " * 6


def form(*extra, **kw):
    return [field("e1", "Title", required=True, marked="required"), field("e2", "Note", at=(20, 260, 300, 40)), submit("e3", at=(20, 320, 120, 40)), *extra]


def answered(outcome, *messages, **kw):
    return [UxInteraction(kind="empty_submit", ref="e3", outcome=outcome, messages=list(messages), screenshot_evidence_id="after", **kw)]


def small(ref, x, **kw):
    return el(ref, name=f"Tool {ref}", at=(x, 100, 16, 16), **kw)


def menu(route, *entries, **kw):
    return screen(route, *(nav(f"e{i}", name, href) for i, (name, href) in enumerate(entries, 1)), **kw)


def rows(first, second):
    return [loud("e1", first, at=(20, 100, 100, 40)), loud("e2", second, at=(128, 100, 100, 40)), BACK]


ENTRIES = [("Orders", "/orders"), ("People", "/people"), ("Reports", "/reports")]
TINY = PLAIN | {"font_size": "10"}

# rule, screens with the problem, screens without it
CASES = [
    ("primary_hidden",
     [screen("/new", field("e1", "Title", required=True), field("e2", "Note"), submit("e3", visible=False), BACK)],
     [screen("/new", *form(), BACK)]),
    ("primary_hidden",  # a filter works without a button
     [screen("/new", field("e1", "Title", required=True), field("e2", "Note"), BACK)],
     [screen("/list", field("e1", "From"), field("e2", "To"), BACK)]),
    ("competing_actions",
     [screen("/a", *(loud(f"e{i}", n, at=(20 + 130 * i, 100, 120, 40)) for i, n in enumerate(["Export", "Share", "Publish"])), BACK)],
     [screen("/a", loud("e1", "Publish"), el("e2", name="Export", at=(150, 100, 120, 40)), el("e3", name="Share", at=(280, 100, 120, 40)), BACK)]),
    ("competing_actions",  # cards that repeat one action
     [screen("/a", *(loud(f"e{i}", n, at=(20 + 130 * i, 100, 120, 40)) for i, n in enumerate(["Export", "Share", "Publish", "Copy"])))],
     [screen("/a", *(loud(f"e{i}", "Add to list", at=(20 + 130 * i, 100, 120, 40)) for i in range(4)))]),
    ("destructive_like_main", [screen("/a", *rows("Save", "Delete"))], [screen("/a", loud("e1", "Save"), el("e2", name="Delete", at=(150, 100, 80, 40)), BACK)]),
    ("destructive_like_main",  # in a question about deleting
     [screen("/a", *rows("Delete account", "Edit"))],
     [screen("/a", *(loud(f"e{i}", n, at=(20 + 105 * i, 100, 100, 40), landmark="dialog", group="dialog-1") for i, n in enumerate(["Delete", "Keep"])), BACK)]),
    ("destructive_unconfirmed",
     [screen("/a", el("e1", name="Delete"), BACK, interactions=[UxInteraction(kind="destructive", ref="e1", outcome="unconfirmed")])],
     [screen("/a", el("e1", name="Delete"), BACK, interactions=[UxInteraction(kind="destructive", ref="e1", outcome="confirmed")])]),
    ("vague_link", [screen("/a", link("e1", "Click here", "/x"))], [screen("/a", link("e1", "Read the delivery terms", "/x"))]),
    ("generic_submit", [screen("/a", *form()[:2], submit("e3", "Submit"))], [screen("/a", *form()[:2], submit("e3", "Submit application"))]),
    ("unlabeled_control", [screen("/a", el("e1"), BACK)], [screen("/a", el("e1", name="Settings"), BACK)]),
    ("placeholder_only",
     [screen("/a", field("e1", "", placeholder="Title"), field("e2", "", placeholder="Note"), submit("e3"))],
     [screen("/a", field("e1", "Title", placeholder="Spring sale"), field("e2", "Note", placeholder="Anything"), submit("e3"))]),
    ("placeholder_only",  # one field beside its button
     [screen("/a", field("e1", "", placeholder="Email"), field("e2", "Name"), submit("e3"))],
     [screen("/a", field("e1", "", placeholder="Email"), submit("e3", "Get news"))]),
    ("refused_silently", [screen("/a", *form(), interactions=answered("silent", status=422))], [screen("/a", *form(), interactions=answered("native"))]),
    ("error_vague",
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Something went wrong.")))],
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Enter a title of 3 letters or more.", ref="e1")))]),
    ("error_vague",
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Invalid input")))],
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Error"), UxMessage(text="Title is required", ref="e1")))]),
    ("error_not_in_words",
     [screen("/a", *form(), interactions=answered("messages", invalid_refs=["e1"]))],
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Title is required"), invalid_refs=["e1"]))]),
    ("error_out_of_view",
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Title is required", in_view=False)))],
     [screen("/a", *form(), interactions=answered("messages", UxMessage(text="Title is required", in_view=False), focus_ref="e1"))]),
    ("technical_text",
     [screen("/a", text("e1", "TypeError: x is not a function"), BACK)],
     [screen("/a", text("e1", "A type error is a mistake in a program. Our course explains the exception."), BACK)]),
    ("technical_text",
     [screen("/a", text("e1", "Hello [object Object]"), BACK)], [screen("/a", text("e1", "We could not save this. Try again in a minute."), BACK)]),
    ("looks_clickable",
     [screen("/a", el("e1", "div", text="Plan", interactive=False), BACK, interactions=[UxInteraction(kind="click", ref="e1", outcome="silent")])],
     [screen("/a", el("e1", "div", text="Plan", interactive=False), BACK, interactions=[UxInteraction(kind="click", ref="e1", outcome="reacted")])]),
    ("empty_unexplained", [screen("/a", BACK, empty_state=True)], [screen("/a", el("e1", name="Add order"), empty_state=True, empty_text="No orders yet")]),
    ("empty_no_next_step",
     [screen("/a", nav("e1", "Home", "/"), empty_state=True, empty_text="No orders yet")],
     [screen("/a", el("e1", name="Add order"), empty_state=True, empty_text="No orders yet")]),
    ("small_targets", [screen("/a", small("e1", 100), small("e2", 118), phone=True)], [screen("/a", small("e1", 100), small("e2", 130), phone=True)]),
    ("small_targets",  # links in a sentence, and the same page on a computer
     [screen("/a", small("e1", 100), small("e2", 110), phone=True)],
     [screen("/a", small("e1", 100, inline=True), small("e2", 110, inline=True), phone=True), screen("/b", small("e1", 100), small("e2", 110))]),
    ("lost_on_phone",
     [screen("/a", loud("e1", "New order"), BACK), screen("/a", loud("e1", "New order", visible=False), BACK, phone=True)],
     [screen("/a", loud("e1", "New order"), BACK), screen("/a", el("e1", name="Order"), BACK, phone=True)]),
    ("lost_on_phone",
     [screen("/a", loud("e1", "New order"), BACK), screen("/a", BACK, phone=True)],
     [screen("/a", loud("e1", "New order"), BACK), screen("/a", el("e1", name="More actions"), BACK, phone=True)]),
    ("small_text", [screen("/a", text("e1", LONG, style=TINY), BACK, phone=True)], [screen("/a", text("e1", LONG), text("e2", "Fine print", style=TINY), BACK, phone=True)]),
    ("long_lines", [screen("/a", text("e1", LONG, line_chars=140), BACK)], [screen("/a", text("e1", LONG, line_chars=78), BACK)]),
    ("inconsistent_words",
     [menu("/a", ("Orders", "/orders")), menu("/b", ("Purchases", "/orders"))],
     [menu("/a", ("Orders", "/orders"), ("Cart (2)", "/cart")), menu("/b", ("All orders", "/orders"), ("Cart (3)", "/cart"))]),
    ("two_words", [screen("/a", link("e1", "Log in", "/in")), screen("/b", el("e1", name="Sign in"))], [screen("/a", link("e1", "Sign in", "/in")), screen("/b", el("e1", name="Sign in"))]),
    ("navigation_order",
     [menu("/a", *ENTRIES), menu("/b", *ENTRIES[::-1])], [menu("/a", *ENTRIES), menu("/b", ENTRIES[0], ("Drafts", "/drafts"), *ENTRIES[1:])]),
    ("button_order",
     [screen(r, submit("e3", at=(x, 300, 80, 40)), el("e4", name="Cancel", group="form-1", at=(140, 300, 80, 40))) for r, x in (("/a", 20), ("/b", 260))],
     [screen(r, submit("e3", at=(20, 300, 80, 40)), el("e4", name="Cancel", group="form-1", at=(140, 300, 80, 40))) for r in ("/a", "/b")]),
    ("asks_again",
     [screen("/help", field("e1", "Your email", autocomplete="email"), submit("e3", "Send"), role="member")],
     [screen("/help", field("e1", "Your email", autocomplete="email", filled=True), submit("e3", "Send"), role="member"),
      screen("/customers/new", field("e1", "Email", autocomplete="email"), submit("e3", "Add customer"), role="member"),
      screen("/help", field("e1", "Your email", autocomplete="email"), submit("e3", "Send"))]),
    ("required_unmarked",
     [screen("/a", field("e1", "Title", required=True), field("e2", "Note"), submit("e3"))],
     [screen("/a", *form()), screen("/b", field("e1", "Title", required=True), field("e2", "Note", required=True), submit("e3"))]),
    ("dead_end", [screen("/done", text("e1", "Thank you"))], [screen("/done", text("e1", "Thank you"), BACK)]),
    ("dead_end", [screen("/done", text("e1", "Thank you"))], [screen("/done", text("e1", "Thank you"), opaque=True)]),
    ("unclear_location",
     [screen(r, BACK, title="Shop", headings=[]) for r in ("/a", "/b", "/c")],
     [screen(r, nav("e1", "Here", r, current=True), title="Shop", headings=[]) for r in ("/a", "/b", "/c")]),
]


def found(screens):
    return {i.rule.key for i in review(screens)}


@pytest.mark.parametrize(("rule", "bad", "good"), CASES, ids=[f"{i}-{c[0]}" for i, c in enumerate(CASES)])
def test_a_rule_sees_the_problem_and_leaves_the_similar_screen_alone(rule, bad, good):
    assert rule in found(bad)
    assert rule not in found(good)


def test_every_rule_has_a_case_and_says_why():
    assert {c[0] for c in CASES} == set(RULES)
    assert all(r.criterion and r.why.endswith((".", "?")) and r.fix.endswith(".") for r in RULES.values())


def test_an_ordinary_application_gets_no_finding():
    def frame(route):
        return [nav("n1", "Orders", "/orders", current=route == "/orders"), nav("n2", "People", "/people", current=route == "/people", at=(200, 20, 80, 40))]

    screens = []
    for phone in (False, True):
        screens += [
            screen("/orders", *frame("/orders"), loud("e1", "New order"), text("e2", "Order 17 for the bakery"), link("e3", "Order 17", "/orders/{id}", at=(20, 300, 200, 40)), phone=phone, role="member"),
            screen("/orders/new", *frame("/orders/new"), *form(), el("e4", name="Cancel", group="form-1", at=(160, 320, 100, 40)), phone=phone, role="member",
                   interactions=answered("messages", UxMessage(text="Enter a title.", ref="e1"), focus_ref="e1")),
            screen("/people", *frame("/people"), el("e1", name="Invite a colleague"), phone=phone, role="member", empty_state=True, empty_text="Nobody is here yet"),
        ]
    assert [(i.key, i.hits[0].measured) for i in review(screens)] == []


def test_one_problem_on_many_pages_is_one_finding_with_all_pages():
    issues = review([screen(f"/p{i}", link("e1", "Click here", "/x")) for i in range(6)])
    assert [i.key for i in issues] == ["ux:vague_link:click here"]
    assert len({h.screen.route for h in issues[0].hits}) == 6
    o = observation(issues[0])
    assert o.kind == "ux_vague_link" and "On 6 pages" in o.detail and "WCAG 2.4.4" in o.detail
    assert o.evidence_ids[:2] == ["shot:/p0", "capture:/p0"]


def test_the_classes_stay_apart():
    kinds = {i.rule.key: observation(i).kind for i in review([
        screen("/a", el("e1"), link("e2", "Click here", "/x"), text("e3", LONG, line_chars=150))])}
    assert kinds == {"unlabeled_control": "unlabeled_control", "vague_link": "ux_vague_link", "long_lines": "improvement"}


def test_the_worst_comes_first_and_another_audit_is_not_repeated():
    screens = [screen("/a", el("e1"), link("e2", "Click here", "/x"), text("e3", LONG, line_chars=150))]
    assert [i.rule.kind for i in review(screens)] == ["broken", "concern", "improvement"]
    assert "unlabeled_control" not in {i.rule.key for i in review(screens, skip=lambda rule, route: rule == "unlabeled_control" and route == "/a")}


def test_what_could_not_be_read_is_not_judged_as_missing():
    for kw in ({"opaque": True}, {"truncated": True}):
        assert found([screen("/a", field("e1", "Title", required=True), field("e2", "Note"), submit("e3", visible=False), **kw)]) <= {"required_unmarked"}


def test_contrast_follows_the_wcag_formula():
    assert ratio("#000000", "#ffffff") == pytest.approx(21)
    assert ratio("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)
    assert ratio("", "#ffffff") is None
    assert is_loud(loud("e1", "Save")) and not is_loud(el("e1", name="Save")) and not is_loud(loud("e1", "Save", disabled=True))
