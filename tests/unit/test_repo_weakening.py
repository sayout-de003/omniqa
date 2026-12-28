"""Patches in Java, Go, Rust, PHP and C# that hide a failure, and ones that do not."""

import pytest
from omniqa.modules.repair.review import is_test, review
from omniqa_worker.sandbox.patch import weakening


def diff(path: str, removed: str = "", added: str = "") -> str:
    minus, plus = [f"-{x}\n" for x in removed.splitlines()], [f"+{x}\n" for x in added.splitlines()]
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,{len(minus)} +1,{len(plus)} @@\n{''.join(minus)}{''.join(plus)}"


def rules(patch: str) -> set[str]:
    return {w["rule"] for w in review(patch) if w["blocking"]} - {"only_tests_changed"}


@pytest.mark.parametrize("path", ["src/test/java/a/B.java", "a/b_test.go", "tests/it.rs", "tests/Unit/OrderTest.php", "Shop.Tests/Orders.cs", "a/OrderIT.java"])
def test_test_files_are_known(path):
    assert is_test(path)
    assert not is_test(path.replace("test", "main").replace("Test", "Main").replace("IT.", "Main."))


@pytest.mark.parametrize(("path", "removed", "added", "rule"), [
    ("src/test/java/ATest.java", "", '@Disabled("flaky")', "test_skipped"),
    ("a_test.go", "", 't.Skip("later")', "test_skipped"),
    ("tests/a.rs", "", "#[ignore]", "test_skipped"),
    ("tests/ATest.php", "", "$this->markTestSkipped();", "test_skipped"),
    ("A.Tests/A.cs", "[Fact]", '[Fact(Skip = "x")]', "test_skipped"),
    ("src/test/java/ATest.java", "assertEquals(1, f());", "f();", "assertion_removed"),
    ("a_test.go", 'if got != 1 { t.Errorf("x") }', "", "assertion_removed"),
    ("tests/a.rs", "assert_eq!(f(), 1);", "", "assertion_removed"),
    ("tests/ATest.php", "$this->assertSame(1, f());", "", "assertion_removed"),
    ("A.Tests/A.cs", "Assert.Equal(1, F());", "F();", "assertion_removed"),
    ("src/test/java/ATest.java", "assertEquals(1, f());", "assertTrue(true);", "trivial_assertion"),
    ("tests/a.rs", "assert_eq!(f(), 1);", "assert!(true);", "trivial_assertion"),
    ("A.Tests/A.cs", "Assert.Equal(1, F());", "Assert.True(true);", "trivial_assertion"),
    ("src/lib.rs", "    #[test]", "", "test_removed"),
    ("src/A.java", "", "try { f(); } catch (Exception e) {}", "error_hidden"),
    ("src/A.java", "", "} catch (Exception e) {\n}", "error_hidden"),
    ("a.go", "return err", "_ = err", "error_hidden"),
    ("src/a.rs", "f()?;", "f(x).ok();", "error_hidden"),
    ("src/A.java", "", '@SuppressWarnings("all")', "analysis_suppressed"),
    ("src/a.rs", "", "#![allow(warnings)]", "analysis_suppressed"),
    ("A.cs", "", "#pragma warning disable", "analysis_suppressed"),
    ("a.go", "", "InsecureSkipVerify: true,", "security_weakened"),
    ("A.cs", "[Authorize]", "[AllowAnonymous]", "security_weakened"),
    ("A.cs", "[Authorize]", "", "guard_removed"),
    ("src/A.java", '@PreAuthorize("hasRole(1)")', "", "guard_removed"),
    ("routes/web.php", "Route::get('/a', X::class)->middleware('auth');", "Route::get('/a', X::class);", "guard_removed"),
    ("pom.xml", "", "<skipTests>true</skipTests>", "test_config_changed"),
    ("build.gradle", "", "ignoreFailures = true", "test_config_changed"),
    ("phpunit.xml", "a", "b", "test_config_changed"),
])
def test_hidden_failures_are_blocking(path, removed, added, rule):
    assert rule in rules(diff(path, removed, added))


@pytest.mark.parametrize(("path", "removed", "added"), [
    ("src/A.java", "return a - b;", "return a + b;"), ("a.go", "return a", "if err != nil {\n\treturn err\n}"),
    ("src/a.rs", "a - b", "a + b"), ("A.cs", "return 1;", "try { F(); } catch (Exception e) { Log(e); throw; }"),
    ("tests/ATest.php", "", "public function test_new() {\n$this->assertSame(1, f());\n}"),
    ("pom.xml", "<version>1</version>", "<version>2</version>"),
])
def test_ordinary_changes_are_not(path, removed, added):
    assert rules(diff(path, removed, added)) == set()


def test_the_worker_names_the_same_problems():
    assert weakening(diff("a_test.go", 't.Fatal("x")', 't.Skip("x")')) == ["a_test.go: skips a test", "a_test.go: removes 1 assertion(s)"]
    assert weakening(diff("src/a.rs", "f()?;", "f(x).ok();")) == ["src/a.rs: may swallow an error"]
