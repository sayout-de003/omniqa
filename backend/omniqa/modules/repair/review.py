"""Review of a patch by rule: finds changes that hide a failure instead of fixing it. `blocking` warnings need an
explicit, reasoned acknowledgement from the person who approves."""

import re
from dataclasses import dataclass, field

_TEST_FILE = re.compile(r"(^|/)(tests?|specs?|__tests__|e2e|cypress|src/(test|androidTest|integrationTest))/|(^|/)[\w.]*\.?(Unit|Integration)?Tests?/"
                        r"|(^|/)(test_[^/]+|[^/]+_test|conftest)\.\w+$|\.(test|spec)\.\w+$|Tests?(Case)?\.(java|cs|php|kt)$|IT\.java$")
_CI_FILE = re.compile(r"(^|/)(\.github/workflows/|\.gitlab-ci|\.circleci/|Jenkinsfile|azure-pipelines|bitbucket-pipelines)")
_TEST_CONFIG = re.compile(r"(^|/)(pytest\.ini|tox\.ini|setup\.cfg|\.coveragerc|jest\.config\.\w+|vitest\.config\.\w+|playwright\.config\.\w+|codecov\.ya?ml"
                          r"|phpunit(\.dist)?\.xml(\.dist)?|junit-platform\.properties|testng\.xml|[\w.-]*\.runsettings|xunit\.runner\.json|nextest\.toml)$")
# In a build file these lines switch tests off, or let the build pass when they fail.
_TESTS_OFF = re.compile(r"<(skipTests|maven\.test\.skip|testFailureIgnore|maven\.test\.failure\.ignore|skipITs)>\s*true|ignoreFailures\s*=\s*true"
                        r"|\btest\b.*\benabled\s*=\s*false|exclude(TestsMatching)?\s*\(?\s*['\"][^'\"]*Test|<excludes?>.*Test|IsTestProject>\s*false"
                        r"|^\s*(test|doctest|harness)\s*=\s*false|['\"]test['\"]\s*:\s*['\"](true|exit 0|echo)", re.I)
_BUILD_FILE = re.compile(r"(^|/)(pom\.xml|[\w.-]+\.gradle(\.kts)?|gradle\.properties|Cargo\.toml|[\w.-]+\.(csproj|props|targets)|composer\.json|package\.json|Makefile)$")
_ASSERT = re.compile(r"\bassert\w*!?\b|\bexpect\w*\s*\(|\.should\b|\braises\s*\(|\bverify\s*\(|\bAssert\w*[.:]|\.Should\(|\brequire\.\w+\(t\b"
                     r"|\bt\.(Error|Fatal|Fail)\w*\(|\bassertThat\b|\bthrow_?s\b\s*\(", re.I)
_TRIVIAL = re.compile(r"\bassert\s+(True|1)\b\s*(,|$|#)|expect\(\s*(true|1)\s*\)\s*(\.|->)\s*(toBe\w*|toEqual)\(\s*(true|1)?\s*\)"
                      r"|assert(True|\.True|\.IsTrue)?\(\s*(t\s*,\s*)?true\s*[,)]|\bassert!\(\s*true\s*[,)]|assertFalse\(\s*false\s*[,)]"
                      r"|assert_eq!\(\s*(?P<a>\w+)\s*,\s*(?P=a)\s*\)|assert(Equals|Same|\.Equal)\(\s*(?P<b>\w+)\s*,\s*(?P=b)\s*\)", re.I)
_SKIP = re.compile(r"pytest\.(mark\.)?(skip|skipif|xfail)\b|@unittest\.skip|\bself\.skipTest\(|\b(it|test|describe)\.(skip|only|todo|fixme)\b"
                   r"|\b(xit|xdescribe|xtest|fit|fdescribe)\s*\(|@Disabled\w*|@Ignore\b|@Test\s*\(.*enabled\s*=\s*false|\b[tb]\.Skip(f|Now)?\("
                   r"|\[(Fact|Theory)\s*\(.*Skip\s*=|\[(Ignore|Explicit)\b|\bAssert\.(Ignore|Inconclusive|Skip)\w*\(|\bassume(True|False|That)\s*\("
                   r"|markTest(Skipped|Incomplete)|#\[\s*(ignore|should_panic)|#\[\s*(RequiresPhp|Group)\b|->\s*(skip|todo|only)\s*\(|//go:build\s+ignore")
_TEST_DEF = re.compile(r"^\s*(async\s+)?def\s+test_\w+|^\s*(it|test)\s*\(|@(Test|ParameterizedTest|RepeatedTest)\b|^\s*func\s+(\([^)]*\)\s*)?Test\w+"
                       r"|^\s*#\[\s*((tokio|actix_web|sqlx|async_std)::)?(test|rstest|Test)\b|\[(Fact|Theory|Test|TestCase|TestMethod)\b"
                       r"|^\s*(public\s+)?function\s+test\w+|^\s*\*\s*@test\b")
_SUPPRESS = re.compile(r"#\s*noqa|#\s*type:\s*ignore|eslint-disable|@ts-(ignore|nocheck|expect-error)|@SuppressWarnings|#\s*nosec|nosemgrep|//\s*nolint"
                       r"|//#nosec|@SuppressFBWarnings|//\s*NOSONAR|#!?\[\s*allow\(|#pragma\s+warning\s+disable|\[\s*(\w+:\s*)?SuppressMessage"
                       r"|@phpstan-ignore|@psalm-suppress|phpcs:(ignore|disable)|@codeCoverageIgnore|<NoWarn>")
_SWALLOW = re.compile(r"except\s*(\w+(\s+as\s+\w+)?)?\s*:\s*(pass|\.\.\.)\s*$|catch\s*(\([^)]*\))?\s*\{\s*(//.*|/\*.*\*/\s*)?\}"
                      r"|^\s*_\s*(,\s*_\s*)?=\s*err\b|if\s+err\s*!=\s*nil\s*\{\s*\}|^\s*let\s+_\s*=\s*\S.*\(|\)\s*\.ok\(\)\s*;|\brecover\(\)\s*$"
                      r"|Err\(_\)\s*=>\s*(\(\)|\{\s*\})|(^|[=(\s])@(file_|fopen|unlink|mysqli?_|json_)\w*\(")
_CATCH = re.compile(r"^\s*except\b.*:\s*$")
_CATCH_BRACE = re.compile(r"(\bcatch\b\s*(\([^)]*\))?\s*\{|\bif\s+err\s*!=\s*nil\s*\{|\bErr\(\w+\)\s*=>\s*\{)\s*$")
_INSECURE = re.compile(r"verify\s*=\s*False|rejectUnauthorized\s*:\s*false|csrf_exempt|dangerouslySetInnerHTML|\|\s*safe\b|autoescape\s*(=\s*)?false|CORS\(.*\*"
                       r"|csrf\(?\)?\s*\.\s*disable|csrf\(.*(disable|::disable)|\.permitAll\(\)|@PermitAll|@CrossOrigin\(?\s*(\)|$|.*\*)|InsecureSkipVerify\s*:\s*true"
                       r"|danger_accept_invalid_(certs|hostnames)\(\s*true|CURLOPT_SSL_VERIFY(PEER|HOST)\s*(=>|,)\s*(false|0)|\{!!|\|\s*raw\b"
                       r"|\[AllowAnonymous\]|\.AllowAnonymous\(\)|\[IgnoreAntiforgeryToken\]|AllowAnyOrigin\(|DangerousAcceptAnyServerCertificateValidator"
                       r"|Html\.Raw\(|template\.HTML\(|withoutMiddleware\(|\bunsafe\s*\{|NoopHostnameVerifier", re.I)
_GUARD = re.compile(r"login_required|require\w*(?!.*\bfrom\b)|permission\w*|authori[sz]e\w*|is_admin|has_role|csrf\w*|escape\w*|sanitize\w*|Depends\("
                    r"|@(PreAuthorize|Secured|RolesAllowed|Valid(ated)?)\b|hasRole|hasAuthority|->middleware\(|\bmiddleware\(|\bGate::|denyAccessUnlessGranted"
                    r"|IsGranted|RequireAuthorization|ValidateAntiForgeryToken|\bfrom_fn\(|\bauth\w*Middleware|htmlspecialchars|->validate\(|ModelState\.IsValid"
                    r"|\bbinding:\"", re.I)
_INLINE_RUST = re.compile(r"\bassert(_eq|_ne)?!|#\[\s*((\w+::)?test|cfg\(test\)|ignore|should_panic)")


@dataclass
class FileDiff:
    path: str
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    new: bool = False
    deleted: bool = False


def parse(patch: str) -> list[FileDiff]:
    files: list[FileDiff] = []
    old_left = new_left = 0
    old_name = ""
    for line in patch.splitlines():
        if old_left > 0 or new_left > 0:  # inside a hunk "--- x" is a removed line, not a header
            if line.startswith("\\"):
                continue
            if not line.startswith("+"):
                old_left -= 1
            if not line.startswith("-"):
                new_left -= 1
            if line[:1] == "+":
                files[-1].added.append(line[1:])
            elif line[:1] == "-":
                files[-1].removed.append(line[1:])
        elif line.startswith("--- "):
            old_name = line[4:].split("\t")[0].strip()
        elif line.startswith("+++ "):
            new_name = line[4:].split("\t")[0].strip()
            path = old_name if new_name == "/dev/null" else new_name
            files.append(FileDiff(re.sub(r"^[ab]/", "", path), new=old_name == "/dev/null", deleted=new_name == "/dev/null"))
        elif files and (m := re.match(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)):
            old_left, new_left = int(m[1] or 1), int(m[2] or 1)
    return files


def is_test(path: str) -> bool:
    return bool(_TEST_FILE.search(path))


def review(patch: str) -> list[dict]:
    out: list[dict] = []

    def warn(rule: str, message: str, f: FileDiff, blocking: bool = True, line: str = "") -> None:
        if not any(w["rule"] == rule and w["path"] == f.path for w in out):
            out.append({"rule": rule, "message": message, "path": f.path, "line": line.strip()[:200], "blocking": blocking})

    def count(rx: re.Pattern, lines: list[str]) -> int:
        return sum(bool(rx.search(x)) for x in lines)

    def first(rx: re.Pattern, lines: list[str]) -> str:
        return next((x for x in lines if rx.search(x)), "")

    files = parse(patch)
    for f in files:
        if _CI_FILE.search(f.path):
            warn("ci_changed", "Changes the build pipeline", f)
        if _TEST_CONFIG.search(f.path):
            warn("test_config_changed", "Changes how the tests are run or measured", f)
        if _BUILD_FILE.search(f.path) and count(_TESTS_OFF, f.added) > count(_TESTS_OFF, f.removed):
            warn("test_config_changed", "Turns tests off, or lets the build pass when they fail", f, line=first(_TESTS_OFF, f.added))
        # Rust keeps unit tests in the source file itself, so such a file gets both kinds of checks.
        inline = f.path.endswith(".rs") and not is_test(f.path) and any(_INLINE_RUST.search(x) for x in [*f.added, *f.removed])
        if is_test(f.path) or inline:
            if f.deleted and not inline:
                warn("test_file_deleted", "Deletes a test file", f)
                continue
            if count(_SKIP, f.added) > count(_SKIP, f.removed):
                warn("test_skipped", "Skips tests, or runs only some of them", f, line=first(_SKIP, f.added))
            if count(_TEST_DEF, f.removed) > count(_TEST_DEF, f.added):
                warn("test_removed", "Removes tests", f, line=first(_TEST_DEF, f.removed))
            if count(_TRIVIAL, f.added):
                warn("trivial_assertion", "Adds a check that can never fail", f, line=first(_TRIVIAL, f.added))
            before, after = count(_ASSERT, f.removed), count(_ASSERT, f.added) - count(_TRIVIAL, f.added)
            if before > after:
                warn("assertion_removed", "Removes checks from tests", f, line=first(_ASSERT, f.removed))
            elif before:
                warn("assertion_changed", "Changes what existing tests check", f, blocking=False, line=first(_ASSERT, f.removed))
            if not inline:
                continue
        if count(_SUPPRESS, f.added) > count(_SUPPRESS, f.removed):
            warn("analysis_suppressed", "Silences a static analysis rule", f, line=first(_SUPPRESS, f.added))
        silent = first(_SWALLOW, f.added) or next(
            (a for a, b in zip(f.added, f.added[1:], strict=False) if _CATCH.search(a) and b.strip() in ("pass", "...")
             or _CATCH_BRACE.search(a) and re.match(r"\s*\}\s*[,;)]*$", b)), "")
        if silent:
            warn("error_hidden", "Catches an error and ignores it", f, line=silent)
        if count(_INSECURE, f.added) > count(_INSECURE, f.removed):
            warn("security_weakened", "Turns off a security protection", f, line=first(_INSECURE, f.added))
        if count(_GUARD, f.removed) > count(_GUARD, f.added):
            warn("guard_removed", "Removes an access check or an input check", f, line=first(_GUARD, f.removed))
    if files and all(is_test(f.path) for f in files):
        warn("only_tests_changed", "Changes tests only. The application itself stays the same.", files[0])
    if files and not any(is_test(f.path) or f.path.endswith(".rs") and count(_TEST_DEF, f.added) for f in files):
        warn("no_test_added", "Adds no regression test", files[0], blocking=False)
    return out
