import pytest
from omniqa.core.errors import Invalid
from omniqa.modules.repair.drafting import new_test
from omniqa.modules.repair.replay import check_configuration, failed_check, relative
from omniqa.modules.repair.service import evaluate
from omniqa_contracts.protocol import RepairVerifyResult

CHECK = {"step_index": 1, "kind": "text_visible"}
TESTS = {"passed": 4, "failed": 0, "exit_code": 0}


def ran(status, step=1):
    return {"status": status, "assertions": [{"step_index": step, "passed": status == "passed", "assertion": {"kind": "text_visible"}}]}


@pytest.mark.parametrize(("before", "after", "tests", "ok", "words"), [
    (ran("failed"), ran("passed"), TESTS, True, "was repeated in the sandbox. It appears without the patch and is gone with it"),
    (ran("failed"), ran("passed"), None, True, "no tests that could be run. The original failure was repeated"),
    (ran("failed"), ran("failed"), TESTS, False, "still appears with the patch"),
    (ran("failed"), ran("failed", 3), TESTS, False, "now fails in another place"),
    (ran("passed"), ran("passed"), TESTS, True, "does not show that the patch fixes it"),
    (ran("passed"), ran("passed"), None, None, "does not show that the patch fixes it"),
    (ran("passed"), ran("failed"), TESTS, False, "fails with it"),
    (ran("failed", 0), ran("failed", 0), TESTS, True, "another place than originally"),
    (ran("failed"), None, TESTS, True, "The original failure was not repeated"),
    (None, None, TESTS, True, "The original failure was not repeated"),
    (None, None, None, None, "The original failure was not repeated"),
])
def test_the_reason_says_whether_the_failure_was_repeated(before, after, tests, ok, words):
    r = RepairVerifyResult(patch_applied=True, sandbox="docker", baseline=tests, patched=tests, replay_before=before, replay=after)
    verdict, reason = evaluate(r, CHECK)
    assert verdict is ok and words in reason


def test_failing_tests_are_not_outweighed_by_the_replay():
    r = RepairVerifyResult(patch_applied=True, sandbox="docker", patched=TESTS, new_failures=["t"], replay_before=ran("failed"), replay=ran("passed"))
    assert evaluate(r, CHECK)[0] is False
    r = RepairVerifyResult(patch_applied=True, sandbox="docker", error="The test suite did not finish in time.", patched={"passed": 0},
                           replay_before=ran("failed"), replay=ran("passed"))
    assert evaluate(r, CHECK)[0] is None


def test_the_reason_for_no_replay_is_given():
    r = RepairVerifyResult(patch_applied=True, sandbox="docker", patched=TESTS, replay_note="No start configuration is set for this repository.")
    assert evaluate(r)[1].endswith("The original failure was not repeated. No start configuration is set for this repository")


def test_addresses_of_the_tested_environment_become_paths():
    steps = [{"do": {"url": "https://Shop.example.com/a?b=1"}}, {"do": {"url": "https://shop.example.com"}}, {"do": {"url": "https://shop.example.com.evil.test/x"}}, {"n": 1}]
    assert relative(steps, "https://shop.example.com/base") == [{"do": {"url": "/a?b=1"}}, {"do": {"url": "/"}}, steps[2], {"n": 1}]


def test_the_failed_check_is_found():
    assert failed_check(ran("failed")) == CHECK and failed_check(ran("passed")) is None and failed_check({}) is None


def test_a_start_configuration_holds_no_secret():
    def check(environment=None, commands=()):
        check_configuration(None, None, commands=list(commands), environment=environment or {}, accounts_environment_id=None)

    check({"SECRET_KEY": "sandbox-only", "DEBUG": "1", "DATABASE_URL": "sqlite:///app.db"}, [["python", "app.py"]])
    for env in ({"SECRET_KEY": "8f2kq0"}, {"DATABASE_URL": "postgres://u:p@db.example.com/x"}, {"X": "ghp_" + "a" * 36}):
        with pytest.raises(Invalid):
            check(env)
    with pytest.raises(Invalid):
        check(commands=[["app", "--key", "sk_live_" + "a" * 12]])


def test_a_suggested_test_is_a_new_test_file():
    assert new_test("tests/test_price.py", "def test_a(): ...", {}) == "def test_a(): ...\n"
    for path in ("shop/price.py", "../tests/test_a.py", "/tests/test_a.py", "tests/test_old.py"):
        with pytest.raises(Invalid):
            new_test(path, "x", {"tests/test_old.py"})
