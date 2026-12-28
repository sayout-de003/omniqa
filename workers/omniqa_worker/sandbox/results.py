"""Test reports. Everything here was written by untrusted code, so parsing is strict and size-limited."""

import json
import re
import xml.etree.ElementTree as ET  # noqa: S405 - documents with a DTD are refused below
from dataclasses import dataclass, field

MAX_REPORT_BYTES = 20 * 1024 * 1024


@dataclass
class Suite:
    exit_code: int | None = None
    timed_out: bool = False
    parsed: bool = False
    passed: set[str] = field(default_factory=set)
    failed: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    messages: dict[str, str] = field(default_factory=dict)

    def summary(self) -> dict:
        failures = sorted(self.failed)
        return {"passed": len(self.passed), "failed": len(self.failed), "skipped": len(self.skipped),
                "failures": failures[:500], "messages": {k: self.messages.get(k, "")[:500] for k in failures[:50]},
                "exit_code": self.exit_code, "timed_out": self.timed_out, "parsed": self.parsed}


def parse_junit(data: bytes, suite: Suite) -> None:
    if len(data) > MAX_REPORT_BYTES or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        return
    try:
        root = ET.fromstring(data)  # noqa: S314
    except ET.ParseError:
        return
    for case in root.iter("testcase"):
        name = "::".join(x for x in (case.get("classname") or case.get("file"), case.get("name")) if x)[:500]
        problem = next((c for c in case if c.tag in ("failure", "error")), None)
        if problem is not None:
            suite.failed.add(name)
            suite.messages[name] = (problem.get("message") or problem.text or "")[:2000]
        elif case.find("skipped") is not None:
            suite.skipped.add(name)
        else:
            suite.passed.add(name)
    suite.passed -= suite.failed  # a teardown error is reported as a second case with the same name
    suite.parsed = bool(suite.passed or suite.failed or suite.skipped)


def parse_jest(data: bytes, suite: Suite) -> None:
    if len(data) > MAX_REPORT_BYTES:
        return
    try:
        doc = json.loads(data)
        for file in doc["testResults"]:
            path = re.sub(r"^/work/src/", "", str(file.get("name", "")))
            if file.get("status") == "failed" and not file.get("assertionResults"):
                suite.failed.add(path)  # the file did not load
                suite.messages[path] = str(file.get("message", ""))[:2000]
            for t in file.get("assertionResults", ()):
                name = f"{path}::{t.get('fullName', t.get('title', ''))}"[:500]
                if t.get("status") == "failed":
                    suite.failed.add(name)
                    suite.messages[name] = "\n".join(map(str, t.get("failureMessages") or ()))[:2000]
                elif t.get("status") == "passed":
                    suite.passed.add(name)
                else:
                    suite.skipped.add(name)
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    suite.parsed = bool(suite.passed or suite.failed or suite.skipped)


def parse_go(data: bytes, suite: Suite) -> None:
    """`go test -json`: one event per line. A package that does not compile has no test events, only its own failure."""
    output: dict[str, str] = {}
    tested: set[str] = set()
    for line in data[:MAX_REPORT_BYTES].splitlines():
        try:
            e = json.loads(line)
            package, test, action = str(e.get("Package") or e.get("ImportPath") or ""), e.get("Test"), e.get("Action")
        except (ValueError, AttributeError):
            continue
        name = f"{package}::{test}"[:500] if test else package[:500]
        if action in ("output", "build-output"):
            if len(output.get(name, "")) < 2000:
                output[name] = output.get(name, "") + str(e.get("Output", ""))
        elif test and action in ("pass", "fail", "skip"):
            tested.add(package)
            {"pass": suite.passed, "fail": suite.failed, "skip": suite.skipped}[action].add(name)
        elif action == "fail" and package not in tested:
            suite.failed.add(name)
    suite.messages |= {n: output.get(n, "")[:2000] for n in suite.failed}
    suite.parsed = bool(suite.passed or suite.failed or suite.skipped)


def parse_cargo(output: str, suite: Suite) -> None:
    """The text of `cargo test`. Its JSON report exists only in unstable versions."""
    where = ""
    for line in output.splitlines():
        if m := re.match(r"\s*Running (?:unittests )?(\S+)(?: \(|$)", line) or re.match(r"\s*(Doc-tests \S+)", line):
            where = m[1]
        elif m := re.match(r"test (.+?)(?: - should panic)? \.\.\. (ok|FAILED|ignored)\b", line):
            name = f"{where}::{m[1]}"[:500]
            {"ok": suite.passed, "FAILED": suite.failed, "ignored": suite.skipped}[m[2]].add(name)
    for name in suite.failed:
        test = re.escape(name.split("::", 1)[1])
        if m := re.search(rf"^---- {test} stdout ----\n([\s\S]*?)(?=\n----|\n\nfailures:|\Z)", output, re.M):
            suite.messages[name] = m[1].strip()[:2000]
    suite.parsed = bool(suite.passed or suite.failed or suite.skipped)


def parse_trx(data: bytes, suite: Suite) -> None:
    if len(data) > MAX_REPORT_BYTES or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        return
    try:
        root = ET.fromstring(data)  # noqa: S314
    except ET.ParseError:
        return
    space = re.match(r"\{[^}]*\}", root.tag)
    ns = space[0] if space else ""
    classes = {t.get("id"): m.get("className", "") for t in root.iter(f"{ns}UnitTest") if (m := t.find(f"{ns}TestMethod")) is not None}
    for r in root.iter(f"{ns}UnitTestResult"):
        name, owner = r.get("testName", ""), classes.get(r.get("testId"), "")
        name = (name if not owner or name.startswith(owner) else f"{owner}.{name}")[:500]
        outcome = r.get("outcome")
        if outcome == "Passed":
            suite.passed.add(name)
        elif outcome in ("NotExecuted", "Inconclusive", "Pending"):
            suite.skipped.add(name)
        else:
            suite.failed.add(name)
            message = r.find(f"{ns}Output/{ns}ErrorInfo/{ns}Message")
            suite.messages[name] = (message.text or "" if message is not None else "")[:2000]
    suite.passed -= suite.failed
    suite.parsed = bool(suite.passed or suite.failed or suite.skipped)


def parse_pytest_text(output: str, suite: Suite) -> None:
    """Fallback when no report file was written: pytest's own -q / -rA lines."""
    for status, name in re.findall(r"^(PASSED|FAILED|ERROR)\s+(\S+)", output, re.M):
        (suite.passed if status == "PASSED" else suite.failed).add(name[:500])
    suite.parsed = bool(suite.passed or suite.failed)


def compare(baseline: Suite | None, patched: Suite) -> tuple[list[str], list[str], list[str]]:
    """(new failures, fixed, missing). A failing test that disappeared or is now skipped is not fixed."""
    if baseline is None:
        return sorted(patched.failed), [], []
    seen = patched.passed | patched.failed | patched.skipped
    return (sorted(patched.failed - baseline.failed), sorted(baseline.failed & patched.passed),
            sorted((baseline.passed | baseline.failed) - seen))
