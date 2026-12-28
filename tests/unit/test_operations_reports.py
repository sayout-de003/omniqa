"""Rendering of report documents. The text is hostile: it comes from the tested application."""

import csv
import io
import json
import re
from datetime import UTC, datetime

import pytest
from omniqa.modules.reporting import render, service
from omniqa.modules.reporting.kinds import INFERRED, Section

EVIL = "<img src=\"http://evil.test/x.png\"/><b>=cmd|' /C calc'!A1 & \u202e"


def document(rows=1):
    s = Section("findings", "Findings <x>", note="Note & more")
    s.figure("open", "Open", 3)
    s.figure("rate", "Rate", None, "%", basis=INFERRED)
    s.table({"title": "Title", "actual": "Actual"},
            [{"title": EVIL, "actual": "=1+1"}, {"title": "guess", "actual": None, "basis": INFERRED}] * rows)
    when = datetime(2026, 1, 2, tzinfo=UTC)
    return {"schema_version": "1.0", "kind": "defects", "title": f"Shop {EVIL}", "scope": {"project_id": "p", "project": EVIL},
            "generated_at": when, "period": {"from": when, "to": when}, "sections": [vars(s)], "limits": ["Only this."]}


def test_html_escapes_and_marks_the_basis():
    html = render.to_html(document())
    assert "<img" not in html and "&lt;img" in html
    assert "Findings &lt;x&gt;" in html and "Note &amp; more" in html
    assert html.count(">Measured</span>") == 3 and html.count(">Inferred</span>") == 2
    assert "not known" in html


def test_csv_is_rectangular_and_has_no_formulas():
    rows = list(csv.reader(io.StringIO(render.to_csv(document()))))
    assert rows[0] == ["section", "basis", "figure", "figure_value", "unit", "title", "actual"]
    assert {len(r) for r in rows} == {7}
    assert rows[3][1] == "measured" and rows[3][6] == "'=1+1" and rows[4][1] == "inferred"


def test_long_tables_say_that_they_are_cut():
    s = Section("x", "X").table({"a": "A"}, [{"a": i} for i in range(600)])
    assert (len(s.rows), s.total, s.truncated) == (500, 600, True)


@pytest.mark.parametrize("rows", [1, 150])
def test_pdf_opens_no_address_and_holds_no_markup_of_the_application(rows):
    data = render.to_pdf(document(rows))
    assert data.startswith(b"%PDF-") and data.rstrip().endswith(b"%%EOF")
    for name in (b"/URI", b"/JavaScript", b"/Launch", b"/EmbeddedFile", b"/Subtype /Image"):
        assert name not in data
    assert (len(re.findall(rb"/Type /Page\b", data)) > 1) == (rows > 1)


def test_a_run_report_becomes_a_pdf():
    finding = {
        "id": "find_1", "title": EVIL, "description": "", "classification": "potential_bug", "severity": "high",
        "confidence": "low", "evidence_level": "correlated", "status": "open", "page_url": "http://shop.test/a", "expected": "x" * 5000,
        "actual": "\u6f22\u5b57", "reproduction": ["Open /a"], "reproduced_count": 1, "attempted_count": 3,
        "source_refs": [{"path": "app.py", "line_start": 3}, {"rule": "R1"}], "root_cause": {"text": "Maybe this", "confidence": "low"}}
    report = {
        "run": {"id": "run_1", "project": "Shop", "environment": "Staging", "base_url": "http://shop.test", "status": "completed",
                "commit_sha": "a" * 40, "branch": None, "application_version": None, "finished_at": "2026-01-02T00:00:00+00:00"},
        "summary": {"executions": service.count([]), "problems": ["A page was skipped"],
                    "coverage": {"features": {"covered": 1, "total": 2, "percent": 50.0}}},
        "gate": {"passed": False, "rules": [{"key": "k", "description": "d", "passed": False, "detail": "t"}]},
        "executions": [{"id": "e", "scenario_id": "s", "title": "T", "category": "api", "priority": 1, "status": "failed",
                        "flaky": True, "quarantined": True, "summary": EVIL, "duration_seconds": 1.0}],
        "findings": [finding], "untested_features": [{"id": "f", "name": "Export", "status": "inferred"}], "limits": "Only this."}
    d = render.run_document(json.loads(json.dumps(report)))
    by_key = {s["key"]: s for s in d["sections"]}
    assert by_key["findings"]["rows"][0]["basis"] == "inferred" == by_key["causes"]["basis"]
    assert [r["percent"] for r in by_key["coverage"]["rows"]] == [50.0, None, None, None]
    assert by_key["scenarios"]["rows"][0]["result"] == "flaky (quarantined)"
    assert render.to_pdf(d).startswith(b"%PDF-")
    page = service.to_html(report | {"summary": report["summary"] | {"coverage": dict.fromkeys(
        ("features", "scenarios", "execution", "source"), {"covered": 0, "total": 0, "percent": None})}})
    assert "<img" not in page and "Where to look. This is not confirmed." in page and ">Inferred</span>" in page
