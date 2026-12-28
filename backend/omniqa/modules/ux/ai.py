"""Asks a model that can see pictures what no measurement answers. Its answers are interpretation: they fill in what is
still unknown, and its concerns never confirm a defect. Everything is tied to an element that really exists."""

import hashlib
import io
import json
import warnings
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

import structlog
from omniqa_contracts.discovery import Observation
from omniqa_contracts.enums import EvidenceLevel, FindingClassification, Severity
from sqlalchemy.orm import Session

from ...adapters.llm import LLMImage, prepare_image
from ...agents import runner
from ...agents.contracts import UX_REVIEW, UxReview
from ...core.errors import AppError
from ...db.models import TestRun
from .screens import Screen, plain, say
from .walkthrough import Flow

log = structlog.get_logger()
PERSONA = "first_time"
MAX_CONCERNS = 3  # per workflow
VIEWS_SHOWN = 2  # heights of the window. More would be scaled down until the text cannot be read
MAX_ELEMENTS, MAX_CHARS = 100, 80_000
CRITERIA = {
    "visibility_of_status": "Nielsen 1, visibility of system status", "match_with_real_world": "Nielsen 2, match with the real world",
    "user_control": "Nielsen 3, user control and freedom", "consistency": "Nielsen 4, consistency and standards",
    "error_prevention": "Nielsen 5, error prevention", "recognition": "Nielsen 6, recognition rather than recall",
    "flexibility": "Nielsen 7, flexibility and efficiency of use", "minimalist_design": "Nielsen 8, aesthetic and minimalist design",
    "error_recovery": "Nielsen 9, help users recover from errors", "help": "Nielsen 10, help and documentation",
}


@dataclass
class Concern:
    observation: Observation
    details: dict[str, Any]
    impact: str
    confidence: str


@dataclass
class Review:
    state: str  # used | failed | no_pictures
    concerns: list[Concern] = field(default_factory=list)


def state(run: TestRun) -> str:
    """Why no model is asked, or "ready"."""
    if not run.config.get("use_llm", True):
        return "off"
    if not runner.available():
        return "no_model"
    return "ready" if runner.can_read_images(UX_REVIEW) else "no_vision"


def picture(db: Session, s: Screen, label: str) -> LLMImage | None:
    """The upper part of the screenshot."""
    from PIL import Image

    from ..evidence.service import read_bytes

    if not s.capture.screenshot_evidence_id:
        return None
    try:
        data = read_bytes(db, s.capture.screenshot_evidence_id)
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as im:
                width, height = s.capture.viewport
                shown = min(im.height, round(im.width / width * height * VIEWS_SHOWN))
                if shown < im.height:
                    out = io.BytesIO()
                    im.crop((0, 0, im.width, shown)).convert("RGB").save(out, "PNG")
                    data = out.getvalue()
    except (AppError, OSError, ValueError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning) as e:
        log.info("ux_picture_unusable", evidence_id=s.capture.screenshot_evidence_id, error=type(e).__name__)
        return None
    return prepare_image(data, label)


def _element(name: str, e: Any) -> dict[str, Any]:
    facts = {"id": f"{name}.{e.ref}", "tag": e.tag, "name": e.name[:80], "text": "" if e.name == e.text else e.text[:100], "label": e.label[:80],
             "placeholder": e.placeholder[:60], "in": e.landmark, "at": [round(v) for v in e.box], "hidden": not e.visible, "disabled": e.disabled,
             "required": e.required, "control": e.interactive}
    return {k: v for k, v in facts.items() if v}


def _context(flow: Flow, names: dict[str, Screen], numbers: dict[int, str], most: int) -> dict[str, Any]:
    screens = []
    for name, s in names.items():
        ranked = sorted(s.capture.elements, key=lambda e: (not e.visible, not e.interactive))[:most]
        wanted = {x.control.ref for x in flow.steps if x.screen is s and x.control}
        ranked += [s.by_ref[r] for r in sorted(wanted - {e.ref for e in ranked})]
        screens.append({"id": name, "route": s.route, "title": s.capture.title[:120], "size": s.view, "headings": [t[:120] for _, t in s.capture.headings[:10]],
                        "elements": [_element(name, e) for e in ranked]})
    return {
        "goal": flow.goal, "persona": "Uses this application for the first time and knows nothing about how it works inside.",
        "steps": [{"step": i + 1, "screen": numbers.get(i, "not shown"), "action": x.action,
                   "control": f"{numbers[i]}.{x.control.ref}" if i in numbers and x.control else None} for i, x in enumerate(flow.steps)],
        "screens": screens,
        "open_questions": [{"step": i + 1, "question": a["question"]} for i, x in enumerate(flow.steps) if i in numbers for a in x.answers if a["answer"] == "unknown"],
    }


def review(db: Session, run: TestRun, flow: Flow, *, known: Collection[tuple[str, str]]) -> Review:
    """Fills open answers of `flow` in place. `known` holds the (route, element) pairs that a rule already reports."""
    names: dict[str, Screen] = {}
    pictures: list[LLMImage] = []
    numbers: dict[int, str] = {}
    # From the end, because the last steps are where the work is done.
    for i in range(len(flow.steps) - 1, -1, -1):
        s = flow.steps[i].screen
        if s is None:
            continue
        name = next((n for n, x in names.items() if x is s), "")
        if not name:
            if len(names) == UX_REVIEW.max_images:
                continue
            name = f"s{len(names) + 1}"
            image = picture(db, s, name)
            if image is None:
                continue
            names[name] = s
            pictures.append(image)
        numbers[i] = name
    if not pictures:
        return Review("no_pictures")
    most = MAX_ELEMENTS
    context = _context(flow, names, numbers, most)
    while len(json.dumps(context, ensure_ascii=False)) > MAX_CHARS and most > 10:
        most //= 2
        context = _context(flow, names, numbers, most)
    try:
        reply: UxReview | None = runner.run_agent(db, UX_REVIEW, context, organization_id=run.organization_id, project_id=run.project_id,
                                                  run_id=run.id, images=pictures)
    except AppError as e:  # too much text even after shortening it
        log.info("ux_review_skipped", project_id=run.project_id, reason=str(e))
        return Review("failed")
    if reply is None:
        return Review("failed")
    real = {f"{name}.{ref}": (s, e) for name, s in names.items() for ref, e in s.by_ref.items()}
    _fill(flow, reply, numbers, real)
    return Review("used", _concerns(flow, reply, real, known))


def _fill(flow: Flow, reply: UxReview, numbers: dict[int, str], real: dict[str, Any]) -> None:
    for a in reply.answers:
        i = a.step - 1
        if i not in numbers or a.answer == "unknown":
            continue
        refs = [r for r in a.refs if r in real]
        if not refs and (a.refs or a.question in ("notice", "understand")):
            continue  # it speaks of something that is not there, or of a control without naming it
        for n, old in enumerate(flow.steps[i].answers):
            if old["question"] == a.question and old["answer"] == "unknown" and old["by"] == "measurement":
                seen = f" ({', '.join(repr(say(real[r][1])) for r in refs[:3])})" if refs else ""
                flow.steps[i].answers[n] = {**old, "answer": a.answer, "basis": a.reason + seen, "by": "model"}


def _concerns(flow: Flow, reply: UxReview, real: dict[str, Any], known: Collection[tuple[str, str]]) -> list[Concern]:
    out: dict[str, Concern] = {}
    for c in reply.concerns:
        found = [real[r] for r in dict.fromkeys(c.refs) if r in real]
        if not found or all((s.route, e.ref) in known for s, e in found) or len(out) == MAX_CONCERNS:
            continue
        s = found[0][0]
        about = hashlib.sha256("|".join(sorted({plain(say(e)) for _, e in found})).encode()).hexdigest()[:12]
        key = f"{prefix(flow)}{c.criterion}:{about}"
        shots = [x for screen, _ in found for x in (screen.capture.screenshot_evidence_id, screen.evidence_id) if x]
        details = {
            "criterion": CRITERIA[c.criterion], "rule": "model", "workflow": flow.key,
            "screens": [{"route": r, "role": role, "viewport": v} for r, role, v in sorted({(x.route, x.role, x.view) for x, _ in found})],
            "elements": [{"route": x.route, "viewport": x.view, "ref": e.ref, "name": say(e), "box": list(e.box),
                          "screenshot_evidence_id": x.capture.screenshot_evidence_id} for x, e in found]}
        out.setdefault(key, Concern(Observation(
            key=key, kind="ux_review", title=c.title, detail=c.detail, page_url=s.capture.url, role=s.role, severity=Severity.LOW,
            evidence_level=EvidenceLevel.AI_INTERPRETATION, evidence_ids=list(dict.fromkeys(shots)),
            data={"classification": FindingClassification.UX_CONCERN, "confidence": c.confidence, "fix": c.suggestion}), details, c.detail, c.confidence))
    return list(out.values())


def prefix(flow: Flow) -> str:
    return f"ux:ai:{flow.key[:200]}:"
