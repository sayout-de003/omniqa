import sys
from pathlib import Path

import pytest
from omniqa_contracts.discovery import Observation, RouteInfo, UiElement
from omniqa_contracts.protocol import AssertionResult, RepairVerifyResult, ScenarioResult
from omniqa_contracts.scenario import Assertion, Target

sys.path.insert(0, str(Path(__file__).parent))
from intelligence_fixtures import analysis  # noqa: E402
from omniqa.adapters.patching import apply_unified_diff  # noqa: E402
from omniqa.agents.contracts import FileEdit, NewFile, PatchProposal  # noqa: E402
from omniqa.core.errors import Invalid  # noqa: E402
from omniqa.modules.defect_intelligence.classify import (  # noqa: E402
    is_application_failure,
    judge,
    judge_observation,
    scenario_finding_key,
)
from omniqa.modules.defect_intelligence.correlate import SourceIndex, correlate, element_of, frames  # noqa: E402
from omniqa.modules.defect_intelligence.service import observation_key  # noqa: E402
from omniqa.modules.repair.drafting import to_patch  # noqa: E402
from omniqa.modules.repair.review import parse, review  # noqa: E402
from omniqa.modules.repair.service import evaluate  # noqa: E402


def failed(kind="text_visible", oracle="specified", severity="high", level="deterministic"):
    return AssertionResult(step_index=1, passed=False, evidence_level=level,
                           assertion=Assertion(kind=kind, oracle=oracle, severity_if_failed=severity))


@pytest.mark.parametrize(("oracle", "category", "reproduced", "attempted", "before", "expected"), [
    ("specified", "functional", 1, 1, False, ("confirmed_bug", "high")),
    ("universal", "functional", 1, 1, True, ("regression", "high")),
    ("specified", "authorization", 1, 1, False, ("security_vulnerability", "high")),
    ("heuristic", "authorization", 1, 1, False, ("potential_bug", "medium")),
    ("specified", "functional", 0, 1, False, ("flaky_test", "medium")),
    ("specified", "functional", 0, 0, False, ("potential_bug", "low")),
])
def test_classification_table(oracle, category, reproduced, attempted, before, expected):
    v = judge(category, [failed(oracle=oracle)], reproduced=reproduced, attempted=attempted, passed_before=before)
    assert (v.classification, v.confidence) == expected


def test_a_model_opinion_never_confirms_anything():
    assert judge("visual", [failed(level="ai_interpretation")], reproduced=3, attempted=3, passed_before=False).classification == "unverified"
    assert judge_observation("visual_diff", "high", "ai_interpretation").classification == "unverified"


def test_a_server_error_in_a_security_scenario_is_a_bug():
    v = judge("security", [failed("no_server_error", "universal")], reproduced=1, attempted=1, passed_before=False)
    assert v.classification == "confirmed_bug"


def test_blocked_and_test_defects_are_not_application_failures():
    r = ScenarioResult(status="failed", assertions=[failed()])
    assert is_application_failure("failed", "application_failure", r)
    assert not is_application_failure("failed", "test_defect", r) and not is_application_failure("blocked", None, r)
    assert not is_application_failure("failed", "application_failure", ScenarioResult(status="failed"))


def test_scenarios_with_one_cause_share_a_finding():
    r = ScenarioResult(status="failed", assertions=[failed("no_server_error", "universal")], failed_requests=[{"method": "POST", "route": "/items/7", "status": 500}])
    assert scenario_finding_key("a", r) == scenario_finding_key("b", r) == "server_error:POST /items/{}"
    js = [ScenarioResult(status="failed", assertions=[failed("no_console_error", "universal")], console_errors=[f"TypeError: x is undefined at app.js:{n}"]) for n in (3, 9)]
    assert scenario_finding_key("a", js[0]) == scenario_finding_key("b", js[1])
    assert scenario_finding_key("obs.o1", ScenarioResult(status="failed", assertions=[failed()])) == "obs:o1"


TRACE = '''Traceback (most recent call last):
  File "/srv/app/shop/gadgets.py", line 15, in list_gadgets
    return load()
  File "/srv/app/shop/store.py", line 4, in load
    raise KeyError("price")
KeyError: 'price'
'''


def test_stack_trace_gives_the_exact_line():
    c = correlate(SourceIndex(analysis()), failed_requests=[{"method": "GET", "route": "/api/gadgets", "status": 500, "body": TRACE}])
    assert (c.locations[0].ref.path, c.locations[0].ref.line_start, c.locations[0].ref.symbol) == ("shop/store.py", 4, "load")
    assert c.confidence == "high" and "shop/store.py:4" in c.root_cause()["text"] and "KeyError" in c.text


def test_without_a_trace_the_handler_is_named_with_less_confidence():
    c = correlate(SourceIndex(analysis()), failed_requests=[{"method": "GET", "route": "/api/gadgets", "status": 500, "body": ""}])
    assert c.locations[0].ref.path == "shop/gadgets.py" and c.confidence == "medium" and c.evidence_level == "correlated"


def test_missing_guard_is_reported_and_compared_with_similar_routes():
    c = correlate(SourceIndex(analysis()), access_failure=True, page_route="/admin/users")
    assert "no access check" in c.text and c.locations[0].ref.path == "shop/admin.py"
    assert any("/admin/audit" in b for b in c.basis)
    guarded = correlate(SourceIndex(analysis()), access_failure=True, page_route="/admin/audit")
    assert not guarded.text


def test_signing_in_is_setup_and_the_failing_page_comes_first():
    a = analysis()
    ref = a.routes[0].ref
    a.routes += [RouteInfo(kind="backend", method=m, path="/login", ref=ref.model_copy(update={"path": "shop/auth.py"})) for m in ("GET", "POST")]
    used = [{"method": "POST", "route": "/login"}, {"method": "POST", "route": "/exports"}, {"method": "GET", "route": "/admin/users"}]
    lines = [x.ref.line_start for x in correlate(SourceIndex(a), requests=used, page_route="/admin/users").locations]
    assert lines == [5, 20]
    assert correlate(SourceIndex(a), requests=used, page_route="/login").locations[0].ref.path == "shop/auth.py"


def test_pages_on_the_way_are_no_suspects():
    a = analysis()
    ref = a.routes[0].ref
    a.routes += [RouteInfo(kind="backend", method="GET", path=p, ref=ref.model_copy(update={"path": f"shop{p}.py"})) for p in ("/home", "/stats")]
    used = [{"method": "GET", "route": r} for r in ("/home", "/admin/users", "/stats")]
    paths = [x.ref.path for x in correlate(SourceIndex(a), requests=used, page_route="/admin/users").locations]
    assert "shop/home.py" not in paths and paths[0] == "shop/admin.py" and "shop/stats.py" in paths


def test_a_script_error_is_one_finding_whether_seen_or_tested():
    o = Observation(kind="js_exception", key="js_exception:/p:1", title="JavaScript error", detail="stack", severity="medium",
                    data={"message": "TypeError: x is null"})
    r = ScenarioResult(status="failed", assertions=[failed("no_console_error", "universal")], console_errors=["TypeError: x is null\n    at /static/a.js:5:8"])
    assert observation_key(o) == scenario_finding_key("page.p", r)


def test_no_source_and_ambiguous_files_give_no_guess():
    assert correlate(None, failed_requests=[{"status": 500, "body": ""}]).root_cause() == {}
    index = SourceIndex(analysis())
    index.files = ["a/util.py", "b/util.py"]
    assert index.file("/srv/util.py") is None and index.file("/srv/b/util.py") == "b/util.py"


def test_javascript_and_java_frames():
    assert frames("TypeError: x\n    at render (https://shop.example.com/src/cart.js:12:5)")[0] == ("/src/cart.js", 12, "render")
    assert frames("at com.acme.Cart.total(Cart.java:33)")[0] == ("com/acme/Cart.java", 33, "total")


def patch(path, removed=(), added=()):
    body = "".join(f"-{x}\n" for x in removed) + "".join(f"+{x}\n" for x in added)
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,{len(removed)} +1,{len(added)} @@\n{body}"


@pytest.mark.parametrize(("rule", "text"), [
    ("test_skipped", patch("tests/test_a.py", ["def test_a():"], ["@pytest.mark.skip", "def test_a():"])),
    ("test_removed", patch("tests/test_a.py", ["def test_a():", "    run()"], [])),
    ("assertion_removed", patch("tests/test_a.py", ["    assert total == 3"], ["    total"])),
    ("trivial_assertion", patch("tests/test_a.py", ["    assert total == 3"], ["    assert True"])),
    ("test_skipped", patch("src/a.test.ts", ["it('x', () => {"], ["it.skip('x', () => {"])),
    ("error_hidden", patch("shop/a.py", ["    save()"], ["    try:", "        save()", "    except Exception:", "        pass"])),
    ("guard_removed", patch("shop/a.py", ["@login_required", "def a():"], ["def a():"])),
    ("ci_changed", patch(".github/workflows/ci.yml", ["  - run: pytest"], ["  - run: true"])),
    ("only_tests_changed", patch("tests/test_a.py", [], ["    assert total == 4"])),
])
def test_patches_that_hide_a_failure_are_blocked(rule, text):
    assert rule in {w["rule"] for w in review(text) if w["blocking"]}


def test_an_honest_patch_has_no_blocking_warning():
    text = patch("shop/a.py", ["    return a + b"], ["    return a - b"]) + patch("tests/test_a.py", [], ["def test_minus():", "    assert minus(3, 1) == 2"])
    assert [w for w in review(text) if w["blocking"]] == []


def test_a_removed_line_that_looks_like_a_header_is_content():
    files = parse("--- a/q.sql\n+++ b/q.sql\n@@ -1,2 +1,1 @@\n--- old comment\n select 1\n")
    assert [f.path for f in files] == ["q.sql"] and files[0].removed == ["-- old comment"]


def proposal(**kw):
    return PatchProposal(**{"strategy": "s", "confidence": "low", "new_files": [], "edits": [FileEdit(path="shop/a.py", old_text="a + b", new_text="a - b")]} | kw)


@pytest.mark.parametrize("original", ["def f(a, b):\n    return a + b\n", "return a + b"])
def test_drafted_patch_applies_to_the_file_it_was_made_from(original):
    test = NewFile(path="tests/test_a.py", content="def test_f():\n    assert f(3, 1) == 2")
    out = apply_unified_diff(to_patch(proposal(new_files=[test]), {"shop/a.py": original}), {"shop/a.py": original}.__getitem__)
    assert out == {"shop/a.py": original.replace("a + b", "a - b"), "tests/test_a.py": test.content + "\n"}


@pytest.mark.parametrize("bad", [
    {"edits": [FileEdit(path="other.py", old_text="a", new_text="b")]}, {"edits": [FileEdit(path="shop/a.py", old_text="missing", new_text="b")]}, {"edits": []},
    {"new_files": [NewFile(path="../tests/test_x.py", content="x")]}, {"new_files": [NewFile(path="shop/backdoor.py", content="x")]},
])
def test_drafts_outside_their_limits_are_refused(bad):
    with pytest.raises(Invalid):
        to_patch(proposal(**bad), {"shop/a.py": "return a + b\n"})


@pytest.mark.parametrize(("result", "ok"), [
    ({"patch_applied": True, "baseline": {"passed": 3, "failed": 1, "exit_code": 1}, "patched": {"passed": 4, "failed": 0, "exit_code": 0}, "fixed": ["t"]}, True),
    ({"patch_applied": True, "baseline": {"passed": 3, "failed": 1, "exit_code": 1}, "patched": {"passed": 3, "failed": 1, "exit_code": 1}}, True),
    ({"patch_applied": True, "baseline": {"passed": 4, "exit_code": 0}, "patched": {"passed": 3, "failed": 1, "exit_code": 1}, "new_failures": ["t"]}, False),
    ({"patch_applied": True, "baseline": {"passed": 4, "exit_code": 0}, "patched": {"passed": 3, "exit_code": 0}}, False),
    ({"patch_applied": True, "patched": {"passed": 3, "exit_code": 0, "missing_tests": ["t"]}}, False),
    ({"patch_applied": True, "patched": {"passed": 0, "exit_code": 5, "parsed": True}}, None),
    ({"patch_applied": False, "sandbox": "docker", "error": "does not apply"}, False),
    ({"patch_applied": False, "error": "No sandbox"}, None),
])
def test_verification_verdict(result, ok):
    assert evaluate(RepairVerifyResult(**result))[0] is ok


def test_a_faulty_element_is_found_in_its_template():
    a = analysis()
    a.elements = [UiElement(path="web/list.html", line_start=12, line_end=12, tag="button", text="Export"),
                  UiElement(path="web/edit.html", line_start=30, line_end=31, tag="input", attributes={"name": "price"}),
                  UiElement(path="web/new.html", line_start=8, line_end=8, tag="input", attributes={"name": "price"})]
    index = SourceIndex(a)
    used = [{"method": "GET", "route": "/admin/users"}]
    dead = correlate(index, requests=used, page_route="/admin/users", element=element_of(Target(role="button", name="Export")))
    assert [(x.ref.path, x.ref.line_start) for x in dead.locations] == [("web/list.html", 12)]
    unclear = correlate(index, requests=used, page_route="/admin/users", element=element_of(html='<input type="text" name="price">'))
    assert "web/edit.html" not in [x.ref.path for x in unclear.locations]  # two templates fit, so none is named
    a.symbols[1].ref.excerpt = 'return render("edit.html")'
    clear = correlate(index, requests=used, page_route="/admin/users", element=element_of(html='<input type="text" name="price">'))
    assert [x.ref.path for x in clear.locations] == ["web/edit.html"]
    assert element_of(html="<div>") == {} and element_of(None) == {}
