"""Report documents (kinds.py) as HTML, CSV and PDF. Everything in a report can come from the tested application, so all
of it is data: escaped for HTML and PDF, never a formula in CSV, and nothing here loads a remote resource."""

import csv
import io
import re
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from jinja2 import Environment as Jinja

from .service import _basis, _cell

BASIS = {"measured": "Measured", "inferred": "Inferred"}
MAX_PDF_ROWS = 200
MAX_PDF_CELL = 300
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def show(v: Any) -> str:
    if v is None:
        return "not known"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M UTC")
    return str(v)


def _shown(row: dict[str, Any], key: str) -> str:
    return BASIS.get(row["basis"], row["basis"]) if key == "basis" else show(row.get(key))


def _period(d: dict[str, Any]) -> str:
    p = d.get("period")
    return f"{show(p['from'])} to {show(p['to'])}" if p else ""


# ---------------------------------------------------------------- CSV
def to_csv(d: dict[str, Any]) -> str:
    """One table: a row per figure and per table row, with the columns of every section."""
    keys = list(dict.fromkeys(c["key"] for s in d["sections"] for c in s["columns"] if c["key"] != "basis"))
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["section", "basis", "figure", "figure_value", "unit", *keys])
    for s in d["sections"]:
        for f in s["figures"]:
            w.writerow(map(_cell, [s["key"], f["basis"], f["label"], f["value"], f["unit"], *[""] * len(keys)]))
        for row in s["rows"]:
            w.writerow(map(_cell, [s["key"], row["basis"], "", "", "", *(row.get(k) for k in keys)]))
    return out.getvalue()


# ---------------------------------------------------------------- HTML
_HTML = Jinja(autoescape=True, trim_blocks=True, lstrip_blocks=True).from_string("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{{ d.title }}</title><style>
body{font:15px/1.5 system-ui,sans-serif;color:#1c2024;max-width:75rem;margin:2rem auto;padding:0 1rem}
h1{font-size:1.6rem}h2{font-size:1.2rem;margin:2.2rem 0 .3rem}.m{color:#5b6470}.t{overflow-x:auto}
table{border-collapse:collapse;width:100%;margin:.6rem 0}
th,td{text-align:left;padding:.35rem .6rem;border-bottom:1px solid #d9dce0;vertical-align:top;overflow-wrap:anywhere}
th{white-space:nowrap}.b{display:inline-block;font-size:.8rem;padding:0 .4rem;border:1px solid #1c2024;border-radius:3px;white-space:nowrap}
.b.inferred{border-style:dashed;font-style:italic;background:#fff4d6}tr.inferred td{background:#fffaf0}
</style></head><body><h1>{{ d.title }}</h1>
<p class="m">{% if period %}{{ period }}. {% endif %}Created {{ show(d.generated_at) }}.
{% for k, v in d.scope.items() if not k.endswith("_id") or k == "environment_id" %}{{ k|replace("_", " ")|capitalize }}: {{ v }}. {% endfor %}</p>
{% macro basis(b) %}<span class="b {{ b }}">{{ BASIS[b] }}</span>{% endmacro %}
{% for s in d.sections %}<section><h2>{{ s.title }} {{ basis(s.basis) }}</h2>
{% if s.note %}<p class="m">{{ s.note }}</p>{% endif %}
{% if s.figures %}<table>{% for f in s.figures %}<tr class="{{ f.basis }}"><th scope="row">{{ f.label }}</th>
<td>{{ show(f.value) }}{% if f.unit and f.value is not none %} {{ f.unit }}{% endif %}{% if f.note %} <span class="m">{{ f.note }}</span>{% endif %}</td>
<td>{{ basis(f.basis) }}</td></tr>{% endfor %}</table>{% endif %}
{% if s.rows %}<div class="t"><table><thead><tr>{% for c in s.columns %}<th scope="col">{{ c.label }}</th>{% endfor %}</tr></thead><tbody>
{% for r in s.rows %}<tr class="{{ r.basis }}">{% for c in s.columns %}<td>{% if c.key == "basis" %}{{ basis(r.basis) }}{% else %}{{ show(r[c.key]) }}{% endif %}</td>{% endfor %}</tr>
{% endfor %}</tbody></table></div>{% elif s.columns %}<p>Nothing to list.</p>{% endif %}
{% if s.truncated %}<p class="m">{{ s.rows|length }} of {{ s.total }} rows are shown.</p>{% endif %}</section>{% endfor %}
<h2>Limits</h2><ul>{% for x in d.limits %}<li>{{ x }}</li>{% endfor %}</ul></body></html>""")


def to_html(d: dict[str, Any]) -> str:
    return _HTML.render(d=d, period=_period(d), show=show, BASIS=BASIS)


# ---------------------------------------------------------------- PDF
@lru_cache
def _fonts() -> tuple[str, str, Any]:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    dejavu = Path("/usr/share/fonts/truetype/dejavu")
    files = [str(dejavu / n) for n in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")]
    if not all(Path(f).is_file() for f in files):
        files = ["Vera.ttf", "VeraBd.ttf"]  # part of ReportLab; Latin only
    for name, file in zip(("Report", "Report-Bold"), files, strict=True):
        pdfmetrics.registerFont(TTFont(name, file))
    return "Report", "Report-Bold", pdfmetrics.getFont("Report").face.charToGlyph


class _Text:
    """Makes text safe for ReportLab's paragraph markup and remembers what could not be shown in full."""

    def __init__(self, glyphs: Any):
        self.glyphs, self.missing, self.cut = glyphs, False, False

    def clean(self, v: Any, limit: int = 4000) -> str:
        s = _CONTROL.sub("", show(v).replace("\r\n", "\n"))
        if len(s) > limit:
            self.cut, s = True, s[:limit].rstrip() + "..."
        out = "".join(c if c in "\n\t" or ord(c) in self.glyphs else "?" for c in s)
        self.missing |= out != s
        return out

    def __call__(self, v: Any, limit: int = 4000) -> str:
        return escape(self.clean(v, limit)).replace("\n", "<br/>")


def to_pdf(d: dict[str, Any]) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, TableStyle

    regular, bold, glyphs = _fonts()
    text = _Text(glyphs)
    wide = any(len(s["columns"]) > 6 for s in d["sections"])
    size, margin = landscape(A4) if wide else A4, 15 * mm
    width = size[0] - 2 * margin
    grey, line, amber = colors.HexColor("#5b6470"), colors.HexColor("#d9dce0"), colors.HexColor("#fff4d6")

    def style(name: str, points: float, font: str = regular, **kw: Any) -> ParagraphStyle:
        return ParagraphStyle(name, fontName=font, fontSize=points, leading=points * 1.3, splitLongWords=1, **kw)

    title, heading = style("title", 17, bold, spaceAfter=4), style("heading", 12, bold, spaceBefore=12, spaceAfter=3, keepWithNext=1)
    body, muted = style("body", 9, spaceAfter=3), style("muted", 8, textColor=grey, spaceAfter=4)
    cell, head = style("cell", 7), style("head", 7, bold)

    def table(rows: list[list[str]], inferred: list[int], shares: list[float], header: bool) -> LongTable:
        data = [[Paragraph(c, head if header and i == 0 else cell) for c in row] for i, row in enumerate(rows)]
        look = [("VALIGN", (0, 0), (-1, -1), "TOP"), ("LINEBELOW", (0, 0), (-1, -1), 0.4, line),
                ("LEFTPADDING", (0, 0), (-1, -1), 3), ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 2), ("BOTTOMPADDING", (0, 0), (-1, -1), 3)]
        look += [("BACKGROUND", (0, i), (-1, i), amber) for i in inferred]
        return LongTable(data, colWidths=[width * x / sum(shares) for x in shares], repeatRows=int(header),
                         style=TableStyle(look))

    story: list[Any] = [Paragraph(text(d["title"], 300), title)]
    about = [f"{_period(d)}."] if d.get("period") else []
    about += [f"Created {show(d['generated_at'])}."] + [
        f"{k.replace('_', ' ').capitalize()}: {v}." for k, v in d["scope"].items() if not k.endswith("_id") or k == "environment_id"]
    story.append(Paragraph(text(" ".join(about), 1500), muted))
    for s in d["sections"]:
        story.append(Paragraph(f"{text(s['title'], 300)} ({BASIS[s['basis']].lower()})", heading))
        if s["note"]:
            story.append(Paragraph(text(s["note"]), muted))
        if s["figures"]:
            rows = [[text(f["label"], MAX_PDF_CELL), text(show(f["value"]) + (f" {f['unit']}" if f["unit"] and f["value"] is not None else ""),
                     MAX_PDF_CELL), BASIS[f["basis"]], text(f["note"], MAX_PDF_CELL)] for f in s["figures"]]
            story += [table(rows, [i for i, f in enumerate(s["figures"]) if f["basis"] == "inferred"], [4, 4, 1.2, 3], False),
                      Spacer(1, 6)]
        shown = s["rows"][:MAX_PDF_ROWS]
        if shown:
            cols = [c["key"] for c in s["columns"]]
            rows = [[text(c["label"], 60) for c in s["columns"]]]
            rows += [[text(_shown(r, k), MAX_PDF_CELL) for k in cols] for r in shown]
            # Wide enough for the usual word, and in proportion to the text above that.
            shares = [min(max(9.0, *(len(r[i]) ** 0.75 for r in rows)), 45.0) for i in range(len(cols))]
            story.append(table(rows, [i for i, r in enumerate(shown, 1) if r["basis"] == "inferred"], shares, True))
        elif s["columns"]:
            story.append(Paragraph("Nothing to list.", body))
        if s["total"] > len(shown):
            story.append(Paragraph(f"{len(shown)} of {s['total']} rows are shown.", muted))
    story.append(Paragraph("Limits", heading))
    story += [Paragraph(text(x), body) for x in d["limits"]]
    if text.cut:
        story.append(Paragraph("Long texts are shortened here. The HTML and JSON formats have them in full.", body))
    if text.missing:
        story.append(Paragraph("A question mark can stand for a character that this PDF's font does not have. "
                               "The HTML format shows all characters.", body))
    footer = text.clean(d["title"], 90)

    def page(canvas: Any, _doc: Any) -> None:
        canvas.setFont(regular, 7)
        canvas.setFillColor(grey)
        canvas.drawString(margin, 8 * mm, footer)
        canvas.drawRightString(size[0] - margin, 8 * mm, f"Page {canvas.getPageNumber()}")

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=size, leftMargin=margin, rightMargin=margin, topMargin=margin, bottomMargin=margin,
                      title=footer, author="OmniQA").build(story, onFirstPage=page, onLaterPages=page)
    return out.getvalue()


# ---------------------------------------------------------------- the report of one run
def _review(f: dict[str, Any]) -> str:
    if other := f["root_cause"].get("same_cause_as"):
        return f"same cause as {other}, not counted again"
    v = f.get("verification") or {}
    return f"{v.get('verdict', '')}{': ' + v['reason'] if v.get('reason') else ''}"


def _quality_sections(q: dict[str, Any] | None) -> list[Any]:
    from .kinds import INFERRED, Section

    if not q:
        return []
    numbers = Section("quality", "Quality", INFERRED, "What was not tested adds nothing to the index. Its weights are a judgement and are not "
                      f"calibrated against real releases. {q['scores'].get('note', '')}".strip())
    numbers.figure("index", "Quality index", q["index"], "of 100", note="" if q["index"] is not None else "Too little was tested")
    numbers.figure("coverage", "Tested, of what the index looks at", round(100 * q["coverage"]), "%")
    for key, label in (("technical", "Technical correctness"), ("business", "Business correctness"), ("user_experience", "User experience")):
        numbers.figure(key, label, (q["scores"].get(key) or {}).get("score"), "of 100")
    numbers.table({"name": "Area", "status": "Status", "score": "Score", "coverage": "Tested, %", "reasons": "Why"}, [
        {"name": d["name"], "status": d["status"].replace("_", " "), "score": "none" if d["score"] is None else d["score"],
         "coverage": round(100 * d["coverage"]), "reasons": " ".join(d["reasons"])} for d in q["dimensions"]])
    ready = Section("readiness", "Readiness", INFERRED, "Not known is not a pass.")
    ready.figure("ready", "Ready", q["readiness"].get("ready"))
    ready.table({"rule": "Rule", "result": "Result", "detail": "Detail"}, [
        {"rule": x["description"], "result": x["result"], "detail": x["detail"]} for x in q["readiness"].get("rules", [])])
    return [numbers, ready]


def run_document(r: dict[str, Any]) -> dict[str, Any]:
    """The stored run report in the common form, for PDF."""
    from .kinds import COVERAGE, INFERRED, LIMITS, Section

    run, n = r["run"], r["summary"]["executions"]
    results = Section("results", "Results")
    for key, label in (("total", "Scenarios"), ("passed", "Passed"), ("failed", "Failed"), ("flaky", "Flaky"),
                       ("skipped", "Skipped"), ("not_evaluated", "Not evaluated")):
        results.figure(key, label, n.get(key))
    problems = Section("problems", "What was not complete").table(
        {"problem": "Problem"}, [{"problem": p} for p in r["summary"].get("problems") or []])
    gate = Section("gate", "Quality gate")
    gate.figure("gate", "Quality gate", {True: "passed", False: "failed"}.get(r["gate"].get("passed"), "not evaluated"))
    gate.table({"rule": "Rule", "result": "Result", "detail": "Detail"}, [
        {"rule": g["description"], "result": "passed" if g["passed"] else "failed", "detail": g["detail"]}
        for g in r["gate"].get("rules", [])])
    quality = _quality_sections(r.get("quality"))
    coverage = Section("coverage", "Coverage", note="Four separate measurements. They cannot be added or averaged.").table(
        {"type": "Type", "covered": "Covered", "total": "Total", "percent": "Percent", "note": "Meaning"},
        [{"type": label, "note": c.get("note") or meaning} | {k: c.get(k) for k in ("covered", "total", "percent")}
         for key, (label, meaning) in COVERAGE.items() for c in [r["summary"]["coverage"].get(key) or {}]])
    findings = Section("findings", "Findings").table(
        {"title": "Finding", "classification": "Type", "severity": "Severity", "confidence": "Confidence", "review": "Second look", "status": "Status",
         "reproduced": "Reproduced", "page_url": "Page", "expected": "Expected", "actual": "Actual", "steps": "Steps"},
        [{k: f[k] for k in ("title", "severity", "confidence", "status", "page_url", "expected", "actual")} | {
            "classification": f["classification"].replace("_", " "), "basis": _basis(f), "review": _review(f),
            "reproduced": f"{f['reproduced_count']} of {f['attempted_count']}",
            "steps": "\n".join(f"{i}. {x}" for i, x in enumerate(f["reproduction"], 1))} for f in r["findings"]])
    causes = Section("causes", "Likely causes and source locations", INFERRED,
                     "Suggestions for where to look. They are not confirmed, unless the application's own error names the place.").table(
        {"title": "Finding", "cause": "Likely cause", "confidence": "Confidence", "source": "Source"},
        [{"title": f["title"], "cause": f["root_cause"].get("text", ""), "confidence": "confirmed" if f["root_cause"].get("confirmed_cause") else f["root_cause"].get("confidence", ""),
          "source": "\n".join(f"{s['path']}:{s.get('line_start') or 1}" for s in f["source_refs"][:5] if s.get("path"))}
         for f in r["findings"] if f["root_cause"].get("text") or any(s.get("path") for s in f["source_refs"])])
    scenarios = Section("scenarios", "Scenarios").table(
        {"title": "Scenario", "category": "Category", "result": "Result", "summary": "Detail"},
        [{"title": e["title"], "category": e["category"], "summary": e["summary"],
          "result": ("flaky" if e["flaky"] else e["status"]) + (" (quarantined)" if e["quarantined"] else "")}
         for e in r["executions"]])
    untested = Section("untested", "Features not tested in this run").table(
        {"name": "Feature", "status": "Status"},
        [{"name": f["name"], "status": f["status"].replace("_", " "),
          "basis": INFERRED if f["status"] in ("inferred", "needs_validation") else "measured"} for f in r["untested_features"]])
    scope = {"environment": run["environment"], "address": run["base_url"], "status": run["status"], "run": run["id"]}
    scope |= {k: run[k] for k in ("branch", "commit_sha", "application_version") if run.get(k)}
    return {"schema_version": "1.0", "kind": "run", "title": f"{run['project']} test report", "scope": scope,
            "generated_at": run["finished_at"] or "while the run is in progress", "period": None, "limits": [r["limits"], *LIMITS[1:]],
            "sections": [vars(s) for s in (results, problems, gate, *quality, coverage, findings, causes, scenarios, untested)
                         if s.rows or s.figures or s.key == "findings"]}
