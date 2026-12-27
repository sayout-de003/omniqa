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
