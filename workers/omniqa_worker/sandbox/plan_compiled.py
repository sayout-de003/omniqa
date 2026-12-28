"""Plans for Java, Go, Rust, PHP and .NET. Reads manifests; runs nothing.

The install stage gets build files and empty placeholder sources, never the project's code. The test stage copies the
downloaded packages next to the project, because most of these tools want to write to their own cache."""

import json
import re
import shlex
import tomllib
from pathlib import Path

from .plan import JUNIT, NoTestSuite, Plan, _read

MAVEN = "maven:3.9.16-eclipse-temurin-21@sha256:99e61abcff91a9b1333463bd8451fb18495d6eba9250ac66a338b518f8278320"
GRADLE = "gradle:9.9.4-jdk21@sha256:19299915aea1616dbc8d366516f60ca5f7c0d6f150b36146c9ba00bb801e2ed2"
GO = "golang:1.27.5-bookworm@sha256:d545147393d9f53226bb60624f0f53a6173493c9d3eb456ec800e15b9152036e"
RUST = "rust:1.100.1-bookworm@sha256:ee8a3230f0354f37138a93947f3e75893448215e160623e125340aa2da114b1d"
PHP = "composer:2.11.4@sha256:e9b7acaf51666397cca0df2e570b7e1bf01a3bb8154737244025b6e215baaa0e"
DOTNET = "mcr.microsoft.com/dotnet/sdk:10.0.405-noble@sha256:20ea3ff66cb468380b277c332b64cf816a385e44179a11f43fbd9385de4b0f60"

GO_REPORT = "/work/report.jsonl"
_SKIP = {"node_modules", "target", "build", "bin", "obj", "vendor", "testdata"}
_JVM = "-Duser.home=/work/tmp -Djava.io.tmpdir=/work/tmp"
_MAVEN_SETTINGS = """<settings><proxies><proxy><id>sandbox</id><active>true</active><protocol>https</protocol>
<host>registry-proxy</host><port>3128</port></proxy></proxies></settings>
"""
_GRADLE_INIT = """allprojects {
  tasks.register('omniqaResolve') {
    doLast {
      configurations.findAll { it.canBeResolved }.each { c ->
        try { c.incoming.artifactView { it.lenient(true) }.files.files } catch (Exception e) { println "not resolved: ${c.name}" }
      }
    }
  }
}
"""


def files_named(root: Path, *patterns: str) -> list[Path]:
    found = {p for pattern in patterns for p in root.rglob(pattern)
             if p.is_file() and not p.is_symlink() and not _SKIP & set(p.relative_to(root).parts[:-1])}
    return sorted(found)[:2000]


def _manifests(root: Path, *patterns: str) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _read(p) for p in files_named(root, *patterns)}


def _beside(manifest: str, path: str) -> str:
    folder = manifest.rpartition("/")[0]
    return f"{folder}/{path}" if folder else path


# ---------------------------------------------------------------- Java
def maven(root: Path, command: list[str] | None) -> Plan:
    files = _manifests(root, "pom.xml")
    jupiter = any(re.search(r"junit-jupiter|junit-bom|spring-boot-starter-test", t) for t in files.values())
    test = "org.junit.jupiter.api.Test" if jupiter else "org.junit.Test"
    for name, text in list(files.items()):
        if not re.search(r"<packaging>\s*pom\s*<", text):
            # A run over an empty project makes Maven fetch what it only asks for while it tests.
            files[_beside(name, "src/test/java/omniqa/WarmUpTest.java")] = \
                f"package omniqa;\npublic class WarmUpTest {{ @{test} public void nothing() {{ }} }}\n"
    files[".omniqa/settings.xml"] = _MAVEN_SETTINGS
    mvn = "mvn -B -ntp -s /deps/in/.omniqa/settings.xml -Dmaven.repo.local=/deps/m2"
    fetch = f"{mvn} dependency:go-offline; a=$?; {mvn} -fae -Dmaven.test.failure.ignore=true test; b=$?; [ $a -eq 0 ] || [ $b -eq 0 ]"
    mine = (command or ["mvn", "test"])[1:]
    return Plan(MAVEN, files, [["sh", "-c", fetch]],
                ["mvn", "-o", "-B", "-ntp", "-fae", "-Dmaven.repo.local=/work/m2", *mine], "junit-files",
                {"JAVA_TOOL_OPTIONS": _JVM}, ("repo.maven.apache.org", "repo1.maven.org"),
                ["Only packages from Maven Central are installed.", "The tests run on Java 21."],
                prepare="cp -r /deps/m2 /work/m2", install_env={"JAVA_TOOL_OPTIONS": "-Duser.home=/tmp"},
                install_seconds=600, memory="4g", pids=1024,
                reports=("*/surefire-reports/*.xml", "*/failsafe-reports/*.xml"))


def gradle(root: Path, command: list[str] | None) -> Plan:
    if any((root / d).is_dir() for d in ("buildSrc", "build-logic")):
        raise NoTestSuite("Gradle projects with their own build code (buildSrc or build-logic) are not supported yet.")
    files = _manifests(root, "*.gradle", "*.gradle.kts", "gradle.properties", "*.versions.toml", "gradle.lockfile")
    files["omniqa-init.gradle"] = _GRADLE_INIT
    mine = (command or ["gradle", "test"])[1:]
    return Plan(GRADLE, files, [["gradle", "--no-daemon", "--console=plain", "-I", "omniqa-init.gradle", "omniqaResolve"]],
                ["gradle", "--offline", "--no-daemon", "--console=plain", "--continue", *mine], "junit-files",
                {"GRADLE_USER_HOME": "/work/gradle", "JAVA_TOOL_OPTIONS": _JVM},
                ("repo.maven.apache.org", "repo1.maven.org", "plugins.gradle.org", "plugins-artifacts.gradle.org"),
                ["Only packages from Maven Central and the Gradle plugin portal are installed.",
                 "The tests run on Java 21 with Gradle 9.9.4, not with the project's Gradle wrapper."],
                prepare="cp -r /deps/gradle /work/gradle",
                install_env={"GRADLE_USER_HOME": "/deps/gradle", "JAVA_TOOL_OPTIONS":
                             "-Duser.home=/tmp -Dhttps.proxyHost=registry-proxy -Dhttps.proxyPort=3128"},
                install_seconds=600, memory="4g", pids=1024, reports=("*/build/test-results/*.xml",))


def java(root: Path, command: list[str] | None) -> Plan:
    wants = command[0].rsplit("/", 1)[-1] if command else ""
    use_gradle = wants.startswith("gradle") or not (root / "pom.xml").is_file()
    return (gradle if use_gradle else maven)(root, command)


# ---------------------------------------------------------------- Go
def go(root: Path, command: list[str] | None) -> Plan:
    files = _manifests(root, "go.mod", "go.sum", "go.work", "go.work.sum")
    vendored = (root / "vendor" / "modules.txt").is_file()
    mine = command or ["go", "test", "./..."]
    if mine[:2] == ["go", "test"] and "-json" not in mine:
        mine = ["go", "test", "-json", *mine[2:]]
    report = "go" if mine[:2] == ["go", "test"] else None
    # The report goes to a file, so that a long output cannot push results out. The end is shown in the log.
    test = ["sh", "-c", f'"$@" > {GO_REPORT} 2>/work/errors.txt; code=$?; tail -c 1000000 {GO_REPORT}; tail -c 100000 /work/errors.txt; exit $code',
            "sh", *mine] if report else mine
    path = {"PATH": "/usr/local/go/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
    return Plan(GO, files, [] if vendored else [["go", "mod", "download"]], test, report,
                {**path, "GOCACHE": "/work/gocache", "GOPATH": "/work/gopath", "GOMODCACHE": "/deps/gomod", "GOTMPDIR": "/work/tmp",
                 "GOPROXY": "off", "GOTOOLCHAIN": "local", "GOFLAGS": "-buildvcs=false"},
                ("proxy.golang.org", "sum.golang.org"), ["Only modules from proxy.golang.org are installed."],
                install_env={**path, "GOCACHE": "/tmp/gocache", "GOPATH": "/tmp/gopath", "GOPROXY": "https://proxy.golang.org",  # noqa: S108
                             "GOTMPDIR": "/tmp"},  # noqa: S108
                install_seconds=600, memory="4g", pids=1024)


# ---------------------------------------------------------------- Rust
def rust(root: Path, command: list[str] | None) -> Plan:
    files = _manifests(root, "Cargo.toml", "Cargo.lock")
    for name, text in list(files.items()):
        if not name.endswith("Cargo.toml"):
            continue
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            raise NoTestSuite(f"{name} is not valid.") from None
        if "package" not in doc:
            continue
        # Cargo refuses a manifest whose files are missing, so each one gets an empty stand-in.
        wanted = ["src/lib.rs", "src/main.rs"]
        wanted += [t["path"] for k in ("bin", "test", "bench", "example") for t in doc.get(k, ()) if isinstance(t, dict) and "path" in t]
        wanted += [doc["lib"]["path"]] if isinstance(doc.get("lib"), dict) and "path" in doc["lib"] else []
        wanted += [b] if isinstance(b := doc["package"].get("build"), str) else []
        for path in wanted:
            if path.startswith("/") or ".." in Path(path).parts:
                raise NoTestSuite(f"{name} names a file outside the project.")
            files.setdefault(_beside(name, path), "fn main() {}\n")
    env = {"PATH": "/usr/local/cargo/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "CARGO_HOME": "/work/cargo",
           "CARGO_TARGET_DIR": "/work/target", "RUSTUP_TOOLCHAIN": "1.100.1", "CARGO_TERM_COLOR": "never", "TMPDIR": "/work/tmp"}
    mine = command or ["cargo", "test"]
    if mine[:2] == ["cargo", "test"]:
        mine = ["cargo", "test", "--offline", "--no-fail-fast", *mine[2:]]
    return Plan(RUST, files, [["cargo", "fetch"]], mine, "cargo" if mine[:2] == ["cargo", "test"] else None, env,
                ("index.crates.io", "static.crates.io"),
                ["Only packages from crates.io are installed.", "The tests run with Rust 1.100.1, not with the project's own toolchain file."],
                prepare="cp -r /deps/cargo /work/cargo", install_env={**env, "CARGO_HOME": "/deps/cargo", "TMPDIR": "/tmp",  # noqa: S108
                                                                       "CARGO_TARGET_DIR": "/tmp/target"},  # noqa: S108
                install_seconds=600, memory="4g", pids=512)


# ---------------------------------------------------------------- PHP
def php(root: Path, command: list[str] | None) -> Plan:
    text = _read(root / "composer.json")
    try:
        doc = json.loads(text)
        wanted = {**(doc.get("require") or {}), **(doc.get("require-dev") or {})}
    except (ValueError, AttributeError, TypeError):
        raise NoTestSuite("composer.json is not valid.") from None
    notes = ["Composer scripts and plugins are not run.", "Private packages are not installed.",
             "PHP extensions that are missing in the test image can make tests fail with and without the patch."]
    if any(isinstance(r, dict) and r.get("type") == "path" for r in (r for x in [doc.get("repositories") or []]
                                                                    for r in (x.values() if isinstance(x, dict) else x))):
        raise NoTestSuite("Composer packages from a local path are not supported yet.")
    files = {"composer.json": text}
    if lock := _read(root / "composer.lock", 20_000_000):
        files["composer.lock"] = lock
    if command:
        test = command
    elif "pestphp/pest" in wanted:
        test = ["vendor/bin/pest"]
    elif "phpunit/phpunit" in wanted or "symfony/phpunit-bridge" in wanted:
        test = ["vendor/bin/phpunit"]
    else:
        test = []
        notes.append("composer.json has no test tool. PHPUnit and Pest are supported.")
    known = bool(test and re.search(r"(^|/)(phpunit|pest)$", test[0]))
    env = {"COMPOSER_HOME": "/tmp/composer", "COMPOSER_CACHE_DIR": "/tmp/composer/cache", "APP_ENV": "test"}  # noqa: S108
    if "laravel/framework" in wanted:
        env |= {"APP_ENV": "testing", "APP_KEY": "omniqa-sandbox-only-not-a-secret"}
    flags = "--no-scripts --no-plugins --no-interaction --ignore-platform-reqs"
    return Plan(PHP, files, [["composer", "install", *flags.split(), "--no-autoloader", "--prefer-dist", "--no-progress"]],
                [*test, f"--log-junit={JUNIT}"] if known else test, "junit" if known else None, env,
                ("repo.packagist.org", "packagist.org", "api.github.com", "codeload.github.com"), notes,
                prepare=f"rm -rf vendor && cp -r /deps/in/vendor vendor && composer dump-autoload {flags} --quiet",
                install_seconds=600)


# ---------------------------------------------------------------- .NET
def dotnet(root: Path, command: list[str] | None) -> Plan:
    files = _manifests(root, "*.csproj", "*.fsproj", "*.vbproj", "*.sln", "*.slnx", "Directory.*.props", "Directory.*.targets",
                       "packages.lock.json")
    solutions = sorted(p for p in files if p.endswith((".sln", ".slnx")) and "/" not in p)
    tests = sorted(p for p, t in files.items() if p.endswith("proj") and re.search(r"Microsoft\.NET\.Test\.Sdk|<IsTestProject>\s*true", t))
    targets = solutions[:1] or tests
    has_tests = bool(tests or command)
    targets = targets or sorted(p for p in files if p.endswith("proj"))
    files[".omniqa/empty/.keep"] = ""
    env = {"NUGET_PACKAGES": "/deps/nuget", "DOTNET_CLI_HOME": "/work/tmp", "TMPDIR": "/work/tmp", "DOTNET_ROLL_FORWARD": "Major",
           "DOTNET_CLI_TELEMETRY_OPTOUT": "1", "DOTNET_NOLOGO": "1", "DOTNET_NUGET_SIGNATURE_VERIFICATION": "false",
           "MSBUILDDISABLENODEREUSE": "1"}
    quoted = " ".join(map(shlex.quote, targets))
    # Restoring again without a source only links the project to the packages that are already there.
    mine = (command or ["dotnet", "test"])[2:] if (command or ["dotnet", "test"])[:2] == ["dotnet", "test"] else None
    if mine is None:
        test, report = command, None
    else:
        extra = " ".join(map(shlex.quote, mine))
        flags = "-p:RestoreSources=/deps/in/.omniqa/empty -p:NuGetAudit=false --logger trx --results-directory /work/results"
        test, report = ["sh", "-c", f"code=0; for p in {quoted}; do dotnet test \"$p\" {flags} {extra} || code=1; done; exit $code"], "trx"
    notes = ["Only packages from nuget.org are installed.", "The tests run on .NET 10, also when the project targets an older version."]
    if not has_tests:
        test, report = [], None
        notes.append("No .NET test project was found.")
    return Plan(DOTNET, files, [["dotnet", "restore", p, "--source", "https://api.nuget.org/v3/index.json", "-p:NuGetAudit=false"] for p in targets],
                test, report, env, ("api.nuget.org",), notes,
                # global.json may ask for an SDK that is not in the image
                prepare="rm -f global.json", install_env={"DOTNET_CLI_HOME": "/tmp", "TMPDIR": "/tmp"},  # noqa: S108
                install_seconds=600, memory="4g", pids=1024, reports=("/work/results/*.trx",))
