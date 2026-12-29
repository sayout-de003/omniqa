import sys
from pathlib import Path

import pytest
from omniqa_contracts.discovery import PageState
from omniqa_contracts.enums import Severity
from omniqa_contracts.scenario import HttpRequest, Login, Target

sys.path.insert(0, str(Path(__file__).parent))
from intelligence_fixtures import OPENAPI, button, discovery, field, form, observation  # noqa: E402
from omniqa.agents.contracts import ProposedCheck, ProposedScenario, ProposedStep, ScenarioProposals  # noqa: E402
from omniqa.modules.scenarios.build import valid_value  # noqa: E402
from omniqa.modules.scenarios.generators import Facts, SourceRoute, generate  # noqa: E402
from omniqa.modules.scenarios.openapi import Doc  # noqa: E402
from omniqa.modules.scenarios.proposals import Inventory  # noqa: E402
from omniqa.modules.scenarios.service import roles_used  # noqa: E402


@pytest.fixture(scope="module")
def specs():
    return {s.key: s for s in generate(discovery())}


def oracles(spec):
    return {a.kind: a.oracle for s in spec.steps for a in s.assertions}


def test_generation_is_repeatable_and_has_no_duplicates(specs):
    again = generate(discovery())
    assert [s.model_dump() for s in again] == [s.model_dump() for s in specs.values()]
    assert len({s.key for s in again}) == len(again)


def test_forms_get_negative_boundary_and_persistence_scenarios(specs):
    prefix = "form./gadgets/new.create."
    cases = {k.removeprefix(prefix) for k in specs if k.startswith(prefix)}
    assert {"valid", "empty", "invalid_email.email", "below_minimum.price", "negative.quantity", "unicode", "html_injection",
            "persists", "double_submit", "search_finds"} <= cases
    assert oracles(specs[prefix + "below_minimum.price"])["field_invalid"] == "specified"
    assert oracles(specs[prefix + "negative.quantity"])["field_invalid"] == "heuristic"
    assert all(specs[prefix + c].mutates_state for c in cases)
    double = specs[prefix + "double_submit"]
    assert any(getattr(s.do, "count", 1) == 2 for s in double.steps)


def test_admin_page_is_checked_for_guests_and_ordinary_users(specs):
    guest, member = specs["access./admin/users.guest"], specs["access./admin/users.member"]
    assert guest.user_role is None and isinstance(guest.steps[0].do, Login) and guest.steps[0].do.role is None
    assert member.user_role == "member" and member.risk == Severity.CRITICAL
    assert "access./admin/users.admin" not in specs and "access./gadgets.member" not in specs
    assert oracles(guest)["element_absent"] == "heuristic"


def test_a_guard_in_the_source_makes_the_expectation_specified():
    found = {s.key: s for s in generate(discovery(), [SourceRoute("GET", "/admin/users", ["require_admin"])])}
    assert oracles(found["access./admin/users.member"])["element_absent"] == "specified"


def test_logout_and_wrong_password(specs):
    assert "auth.logout.member" in specs
    wrong = specs["auth.login.wrong_password"]
    assert any("wrong-" in getattr(s.do, "value", "") for s in wrong.steps) and wrong.user_role == "member"


def test_editing_records_that_already_exist_counts_as_destructive():
    b = discovery()
    b.pages[1].forms.append(form("edit", "edit", [field("name")]))
    b.pages[1].forms[-1].submit.name = "Update"
    found = {s.key: s for s in generate(b)}
    assert found["form./gadgets.edit.valid"].destructive and not found["form./gadgets/new.create.valid"].destructive


def test_observations_become_repeatable_scenarios():
    b = discovery(observations=[
        observation(), observation(key="o2", kind="dead_control", title="Dead", target=Target(role="button", name="Export")),
        observation(key="o3", kind="axe_violation", title="Contrast"), observation(key="o4", kind="server_error", title="500", data={}, page_url="")])
    found = {s.key: s for s in generate(b)}
    assert oracles(found["obs.o1"]) == {"http_status": "universal"}
    assert oracles(found["obs.o2"]) == {"state_changed": "heuristic"}
    assert "obs.o3" not in found and "obs.o4" not in found


def test_openapi_scenarios():
    found = {s.key: s for s in generate(discovery(openapi=OPENAPI))}
    assert oracles(found["api.GET /notes.anonymous"])["http_status"] == "specified"
    assert found["api.GET /notes.anonymous"].steps[0].do.url == "/api/notes"
    assert "api.GET /health.anonymous" not in found and found["api.GET /health.contract"].user_role is None
    assert {"api.POST /notes.missing_title", "api.POST /notes.min_amount", "api.POST /notes.long_title", "api.POST /notes.type_amount"} <= found.keys()
    assert "title" not in found["api.POST /notes.missing_title"].steps[0].do.json_body
    life = found["api./notes.delete"]
    assert [s.do.action for s in life.steps] == ["http_request", "extract", "http_request", "http_request"]
    assert life.steps[2].do.url == "/api/notes/{{vars.id}}" and not life.destructive
    # Calls without a known record never use an id that could belong to someone.
    assert all("999999999" in s.do.url for k, x in found.items() if "/notes/{id}" in k for s in x.steps if isinstance(s.do, HttpRequest))


def test_recursive_and_nullable_schemas_are_inlined():
    schema = Doc(OPENAPI).inline({"$ref": "#/components/schemas/Note"})
    assert "$ref" not in str(schema)
    assert Doc({}).inline({"type": "string", "nullable": True}) == {"anyOf": [{"type": "string"}, {"type": "null"}]}


def test_roles_used_covers_requests_and_sign_ins():
    found = {s.key: s for s in generate(discovery(openapi=OPENAPI))}
    assert roles_used(found["api./notes.create_read"]) == ["member"]
    assert roles_used(found["access./admin/users.guest"]) == []


@pytest.mark.parametrize(("control", "value"), [
    (field("qty", input_type="number", attributes={"min": "5"}), "5"), (field("age", input_type="number", attributes={"max": "-2"}), "-2"),
    (field("code", attributes={"maxlength": "10"}), "{{unique}}"), (field("size", kind="select", options=["Select one", "Large"]), "Large")])
def test_valid_values_respect_the_field(control, value):
    assert valid_value(control) == value


def proposal(**kw):
    base = {"slug": "x", "title": "Journey", "objective": "", "category": "workflow", "risk": "high", "role": "member", "changes_data": False, "deletes_data": False,
            "steps": [ProposedStep(title="Open", action="open_page", ref="p2", value=""), ProposedStep(title="Search", action="fill", ref="c4", value="a")],
            "checks": [ProposedCheck(after_step=1, kind="text_visible", ref="", value="a")]}
    return ProposedScenario(**base | kw)


def test_a_dropdown_keeps_its_choice():
    role = field("role", kind="select", input_type=None, options=["staff", "manager"], attributes={"selected": "manager"})
    assert valid_value(role) == "manager"
    assert valid_value(role.model_copy(update={"attributes": {"selected": "gone"}})) == "staff"


@pytest.mark.parametrize("fields, tested", [
    ([], False), ([field("active", kind="checkbox", input_type="checkbox")], False), ([field("name", required=True)], True)])
def test_the_access_of_an_existing_account_is_left_alone(fields, tested):
    role = field("role", kind="select", input_type=None, options=["staff", "manager"], attributes={"selected": "manager"})
    page = PageState(key="u", url="https://shop.example.com/admin/users", route="/admin/users", roles=["admin"], status=200,
                     forms=[form("access", "create", [role, *fields])])
    keys = {s.key for s in generate(Facts(discovery(pages=[page])))}
    assert any(k.startswith("form./admin/users") for k in keys) is tested


def test_model_proposals_can_only_use_what_was_discovered():
    inv = Inventory(Facts(discovery()))
    good = inv.build(proposal())
    assert good.key == "llm.area.gadget.x" and good.mutates_state
    assert all(a.oracle != "specified" for s in good.steps for a in s.assertions)
    bad = [proposal(role="root"), proposal(checks=[ProposedCheck(after_step=9, kind="state_changed", ref="", value="")]),
           proposal(steps=[ProposedStep(title="Open", action="open_page", ref="https://evil.test", value="")],
                    checks=[ProposedCheck(after_step=0, kind="state_changed", ref="", value="")]),
           proposal(checks=[ProposedCheck(after_step=0, kind="control_visible", ref="c999", value="")])]
    assert inv.build_all(ScenarioProposals(scenarios=bad)) == []


def test_a_destructive_control_overrides_the_models_own_flag():
    b = discovery()
    b.pages[1].forms[0].submit.destructive_hint = True
    inv = Inventory(Facts(b))
    cid = next(k for k, (c, _) in inv.controls.items() if c.destructive_hint)
    steps = [ProposedStep(title="Open", action="open_page", ref="p2", value=""), ProposedStep(title="Go", action="click", ref=cid, value="")]
    assert inv.build(proposal(steps=steps, deletes_data=False)).destructive


def test_buttons_of_every_role_are_tried_on_a_record_of_their_own():
    b = discovery()
    page = b.pages[1].model_copy(update={"key": "one", "url": "https://shop.example.com/gadgets/7", "route": "/gadgets/{id}", "forms": [],
                                         "roles": ["member"], "controls": [button("Archive gadget"), button("Send gadget"), button("Cancel")]})
    b.pages += [page, page.model_copy(update={"key": "one-admin", "roles": ["admin"], "controls": [button("Ship gadget"), button("Archive gadget")]})]
    found = {s.key: s for s in generate(b)}
    archive, ship = found["action./gadgets/{id}.archive-gadget.works"], found["action./gadgets/{id}.ship-gadget.works"]
    assert (archive.user_role, ship.user_role) == ("member", "admin") and archive.feature_key.endswith("gadget.archive")
    assert [s.setup for s in archive.steps[-4:]] == [True, True, False, False] and archive.steps[1].do.url.endswith("/gadgets/new")
    assert not any(k.startswith("action.") and ("send" in k or "cancel" in k) for k in found)  # one may reach people, one closes a form


def test_a_record_that_is_only_needed_has_the_required_fields_only():
    found = {s.key: s for s in generate(discovery(openapi=OPENAPI))}
    assert set(found["api./notes.create_read"].steps[0].do.json_body) == {"title", "amount"}
    assert set(found["api./notes.delete"].steps[0].do.json_body) == {"title"}
    assert set(found["api.POST /notes.required_only"].steps[0].do.json_body) == {"title"}


def test_an_example_fills_optional_fields_that_may_be_null():
    def maybe(kind):
        return {"anyOf": [{"type": kind}, {"type": "null"}]}

    doc = Doc({"openapi": "3.1.0", "paths": {}})
    schema = {"type": "object", "required": ["name"], "properties": {
        "name": {"type": "string"}, "price": maybe("integer"), "note": {"type": ["string", "null"]}, "owner_id": maybe("integer"), "tags": maybe("array")}}
    assert set(doc.example(schema)) == {"name", "price", "note"} and set(doc.least(schema)) == {"name"}


def test_a_page_is_not_recognised_by_a_person_or_a_record():
    def page(route, heading, role, *names):
        return PageState(key=f"{route}-{role}", url=f"https://shop.example.com{route}", route=route, heading=heading, roles=[role], status=200,
                         controls=[button(n) for n in names])

    def marker(*pages):
        facts = Facts(discovery(pages=list(pages)), [])
        found = facts.marker(facts.pages[0])
        return found and found.name

    assert marker(page("/start", "Reports", "member")) == "Reports"
    assert marker(page("/start", "Welcome, Ann Admin", "admin", "Add note")) == "Add note"
    assert marker(page("/gadgets/{id}", "Projector", "member", "Edit gadget")) == "Edit gadget"
    assert marker(page("/start", "Ann", "admin", "Add user", "Add note"), page("/start", "Ben", "member", "Add note")) == "Add note"
    assert marker(page("/start", "Hello Ann", "admin")) is None
