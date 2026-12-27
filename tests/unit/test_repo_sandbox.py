import json

import pytest
from omniqa.adapters.patching import apply_unified_diff
from omniqa.core.errors import Conflict, Invalid
from omniqa_worker.sandbox.patch import PatchRejected, apply_patch, check_patch, weakening
from omniqa_worker.sandbox.plan import NoTestSuite, make_plan
from omniqa_worker.sandbox.results import Suite, compare, parse_jest, parse_junit

GOOD = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"


def diff(path: str) -> str:
    return f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-a\n+b\n"


@pytest.mark.parametrize("patch", [
    "", "no headers", diff("../x"), diff("/etc/passwd"), diff(".git/config"), diff("a/../../x"),
    "diff --git a/l b/l\nnew file mode 120000\n--- /dev/null\n+++ b/l\n@@ -0,0 +1 @@\n+/etc\n",
    "diff --git a/x b/x\nGIT binary patch\n--- a/x\n+++ b/x\n"])
def test_dangerous_patches_are_refused(patch):
    with pytest.raises(PatchRejected):
        check_patch(patch)


def test_patch_applies_only_when_it_matches(tmp_path):
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    assert apply_patch(tmp_path, GOOD) == ["calc.py"]
    assert "a + b" in (tmp_path / "calc.py").read_text()
    with pytest.raises(PatchRejected, match="does not apply"):
        apply_patch(tmp_path, GOOD)


def test_weakened_tests_are_called_out():
    patch = ("--- a/tests/test_a.py\n+++ b/tests/test_a.py\n@@ -1,3 +1,3 @@\n+@pytest.mark.skip\n def test_a():\n"
             "-    assert f() == 1\n+    f()\n--- a/app.py\n+++ b/app.py\n@@ -1 +1,2 @@\n+    except Exception: pass\n")
    assert weakening(patch) == ["tests/test_a.py: skips a test", "tests/test_a.py: removes 1 assertion(s)",
                                "app.py: may swallow an error"]
    assert weakening(GOOD) == []


def test_junit_and_jest_reports():
    s = Suite()
    parse_junit(b'<testsuites><testsuite><testcase classname="t" name="a"/><testcase classname="t" name="b">'
                b'<failure message="boom"/></testcase><testcase classname="t" name="c"><skipped/></testcase>'
                b'</testsuite></testsuites>', s)
    assert (s.passed, s.failed, s.skipped, s.messages["t::b"]) == ({"t::a"}, {"t::b"}, {"t::c"}, "boom")
    j = Suite()
    parse_jest(json.dumps({"testResults": [
        {"name": "/work/src/a.test.js", "status": "failed", "assertionResults": [
            {"fullName": "adds", "status": "passed"}, {"fullName": "subs", "status": "failed", "failureMessages": ["no"]}]},
        {"name": "/work/src/b.test.js", "status": "failed", "message": "SyntaxError", "assertionResults": []}]}).encode(), j)
    assert j.passed == {"a.test.js::adds"} and j.failed == {"a.test.js::subs", "b.test.js"}


@pytest.mark.parametrize("data", [b"not xml", b'<!DOCTYPE x [<!ENTITY a "b">]><testcase name="a"/>', b"<testsuite/>"])
def test_hostile_or_empty_reports_count_as_no_result(data):
    s = Suite()
    parse_junit(data, s)
    assert not s.parsed and not s.passed


def test_a_deleted_or_skipped_failing_test_is_not_fixed():
    before = Suite(passed={"a"}, failed={"b", "c", "d"})
    after = Suite(passed={"b"}, failed={"d", "e"}, skipped={"c"})
    assert compare(before, after) == (["e"], ["b"], ["a"])


def test_python_plan_installs_registry_packages_only(tmp_path):
    (tmp_path / "requirements.txt").write_text("flask==3.0\n-e .\ngit+https://evil/x\n--index-url https://evil\n")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndependencies=["httpx"]\n[project.optional-dependencies]\ntest=["respx"]\ndocs=["sphinx"]\n')
    p = make_plan(tmp_path)
    assert p.install_files["requirements.txt"].split() == ["flask==3.0"]
    assert p.install_files["omniqa-generated.txt"].split() == ["httpx", "respx"]
    assert p.report == "junit" and len(p.notes) == 3


def test_node_plans(tmp_path):
    pkg = tmp_path / "package.json"
    pkg.write_text('{"devDependencies": {"vitest": "2"}}')
    p = make_plan(tmp_path)
    assert p.test[0] == "vitest" and "--ignore-scripts" in p.install[0]
    for bad in ('{"workspaces": ["a"]}', '{"scripts": {}}', "[]"):
        pkg.write_text(bad)
        with pytest.raises(NoTestSuite):
            make_plan(tmp_path)


def test_in_memory_patch_matches_exactly():
    files = {"calc.py": "def add(a, b):\n    return a - b\n"}
    assert apply_unified_diff(GOOD, files.__getitem__) == {"calc.py": "def add(a, b):\n    return a + b\n"}
    with pytest.raises(Conflict):
        apply_unified_diff(GOOD, lambda _p: "something else\n")
    assert apply_unified_diff("--- /dev/null\n+++ b/n.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n", files.get) == {"n.py": "x = 1\ny = 2\n"}
    assert apply_unified_diff("--- a/n.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n", lambda _p: "x\n") == {"n.py": None}
    with pytest.raises(Invalid):
        apply_unified_diff("rename from a\nrename to b\n", files.get)


@pytest.mark.parametrize(("old", "tail", "new"), [
    ("a", "-a\n\\ No newline at end of file\n+b\n", "b\n"),
    ("a\n", "-a\n+b\n\\ No newline at end of file\n", "b"),
    ("a", "-a\n\\ No newline at end of file\n+b\n\\ No newline at end of file\n", "b")])
def test_missing_final_newlines(old, tail, new):
    assert apply_unified_diff("--- a/f\n+++ b/f\n@@ -1 +1 @@\n" + tail, lambda _p: old) == {"f": new}
