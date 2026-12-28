"""Cognitive walkthroughs of the main workflows. The method (Wharton, Rieman, Lewis and Polson, 1994) asks four questions
at each step. A measurement answers what it can; the rest stays "unknown" and is never guessed."""

import hashlib
import json
import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from omniqa_contracts.discovery import DiscoveryBundle, FormInfo, PageState, Transition
from omniqa_contracts.quality import UxElement

from .heuristics import VAGUE_LINK
from .screens import Screen, is_submit, plain, say

QUESTIONS = ("goal", "notice", "understand", "progress")
MAX_STEPS = 6
VERSION = 1  # raise it when a change here or in the agent's contract should make every workflow be reviewed again
CHECKOUT = re.compile(r"\b(checkout|check out|cart|basket|order|payment|pay|booking|book|reservation|subscribe)\b", re.I)
_LITTLE = {"the", "and", "for", "with", "your", "you", "this", "that", "from", "into", "new", "first", "page", "way", "something"}


@dataclass
class Step:
    page: PageState
    screen: Screen | None  # None when the page was not captured
    action: str
    control: UxElement | None
    after: PageState | None  # None at the last step, which would change data and is not taken here
    answers: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class Flow:
    key: str
    goal: str
    role: str
    steps: list[Step]
    reached: bool  # whether a way from the start to this page was seen
    content_hash: str = ""

    def dump(self) -> list[dict[str, Any]]:
        return [{"screen": s.page.route, "action": s.action, "answers": s.answers} for s in self.steps]


def _role(page: PageState, prefer_guest: bool) -> str:
    known = sorted(r for r in page.roles if r != "guest")
    return "guest" if not known or (prefer_guest and "guest" in page.roles) else known[0]


def _targets(bundle: DiscoveryBundle) -> list[tuple[str, str, PageState, FormInfo | None]]:
    """(kind, goal, page, form) of the workflows worth walking through, at most one of each kind."""
    pages = [p for p in bundle.pages if (p.status or 200) < 400]
    out: list[tuple[str, str, PageState, FormInfo | None]] = []

    def first(kind: str, goal: str, found: list[tuple[PageState, FormInfo | None]]) -> None:
        if found:
            page, form = min(found, key=lambda x: (len(x[0].route.split("/")), x[0].route))
            out.append((kind, goal.format(page.heading or page.title or page.route), page, form))

    forms = [(p, f) for p in pages for f in p.forms]
    first("sign_up", "Get an account", [(p, f) for p, f in forms if f.purpose == "register"])
    pay = [(p, f) for p, f in forms if f.purpose in ("create", "edit", "other") and CHECKOUT.search(
        re.sub(r"[/_-]", " ", f"{p.route} {p.heading} {f.submit.name if f.submit else ''}"))]
    first("first_record", "Create the first entry: {}", [(p, f) for p, f in forms if f.purpose == "create" and (p, f) not in pay])
    first("checkout", "Complete the order or booking: {}", pay)
    return out


def _path(bundle: DiscoveryBundle, role: str, target: PageState) -> list[Transition] | None:
    """The shortest way that this role was seen to take. None when there is none."""
    mine = [p for p in bundle.pages if role in (p.roles or ["guest"])]
    start = next((p for p in mine if p.route == "/"), mine[0] if mine else None)
    if start is None:
        return None
    came: dict[str, Transition | None] = {start.key: None}
    queue = deque([start.key])
    while queue:
        at = queue.popleft()
        if at == target.key:
            way = []
            while (t := came[at]) is not None:
                way.append(t)
                at = t.from_key
            return way[::-1]
        for t in bundle.transitions:
            if t.role == role and t.from_key == at and t.to_key not in came:
                came[t.to_key] = t
                queue.append(t.to_key)
    return None


def _control(screen: Screen | None, t: Transition, to: PageState) -> UxElement | None:
    if screen is None:
        return None
    wanted = plain((t.target.name or t.target.text or t.target.label or "") if t.target else "")
    named = [e for e in screen.capture.elements if e.interactive and wanted and plain(e.name) == wanted]
    linked = [e for e in screen.capture.elements if e.interactive and e.href and e.href.rstrip("?") == to.route]
    return next((e for e in [*named, *linked] if e.visible), next(iter([*named, *linked]), None))


def _submit(screen: Screen | None, form: FormInfo | None) -> UxElement | None:
    if screen is None or form is None:
        return None
    sends = [e for e in screen.capture.elements if is_submit(e)]
    wanted = plain(form.submit.name) if form.submit else ""
    return next((e for e in sends if wanted and plain(e.name) == wanted), sends[0] if len(sends) == 1 else None)


def _answer(question: str, answer: str, basis: str, evidence_id: str | None) -> dict[str, Any]:
    return {"question": question, "answer": answer, "basis": basis, "evidence_id": evidence_id, "by": "measurement"}


def _words(text: str) -> set[str]:
    return {w for w in plain(text).split() if len(w) > 2} - _LITTLE


def measure(step: Step, goal: str) -> list[dict[str, Any]]:
    s, e = step.screen, step.control
    proof = (s.capture.screenshot_evidence_id or s.evidence_id) if s else None

    def say_it(question: str, answer: str, basis: str) -> dict[str, Any]:
        return _answer(question, answer, basis, proof)

    out = [say_it("goal", "unknown", "Whether a person wants to take this step cannot be measured.")]
    if s is None:
        why = "This page was not captured."
        return out + [say_it(q, "unknown", why) for q in QUESTIONS[1:]]
    if e is None:
        why = "The control for this step was not found in the capture."
        out += [say_it("notice", "unknown", why), say_it("understand", "unknown", why)]
    else:
        if not e.visible:
            out.append(say_it("notice", "no", f"{say(e)!r} exists on the page and is not visible at {s.view}."))
        elif e.box[1] < s.capture.viewport[1]:
            out.append(say_it("notice", "yes", f"{say(e)!r} is visible without scrolling at {s.view}."))
        else:
            out.append(say_it("notice", "unknown", f"{say(e)!r} is visible only after scrolling {e.box[1] - s.capture.viewport[1]:.0f} px or more."))
        ahead = f"{goal} {step.after.heading if step.after else ' '.join(t for _, t in s.capture.headings)}"
        if not (e.name or e.text):
            out.append(say_it("understand", "no", "The control has no name."))
        elif plain(e.name) in VAGUE_LINK:
            out.append(say_it("understand", "no", f"{e.name!r} does not say where it leads."))
        elif shared := _words(e.name) & _words(ahead):
            out.append(say_it("understand", "yes", f"{e.name!r} uses the words of the goal or of the next page: {', '.join(sorted(shared))}."))
        else:
            out.append(say_it("understand", "unknown", f"{e.name!r} shares no word with the goal, which may still be clear to a person."))
    out.append(say_it("progress", *_progress(step)))
    return out


def _progress(step: Step) -> tuple[str, str]:
    if step.after is not None:
        old, new = (plain(p.heading or p.title) for p in (step.page, step.after))
        if step.after.dialogs and not step.page.dialogs:
            return "yes", "A dialog opens."
        if new and old != new:
            return "yes", f"The next page has its own heading: {(step.after.heading or step.after.title)!r}."
        return "unknown", "The next page has the same heading or none."
    refused = next((i for i in step.screen.capture.interactions if i.kind == "empty_submit" and step.control and i.ref == step.control.ref), None)
    if refused and refused.outcome == "silent":
        return "no", "Sent with an empty required field, the form changed nothing on the screen."
    return "unknown", "The last step was not taken here, because it would change data."


def _signature(s: Screen) -> dict[str, Any]:
    """What a person reads and can use. Positions, numbers and the entries of lists change without a new design."""
    repeated = ("li-", "tr-")
    seen = {json.dumps([e.tag, e.role, plain(e.name or e.text), plain(e.label), e.placeholder, e.visible, e.disabled, e.landmark,
                        e.style.get("color"), e.style.get("background"), e.style.get("font_size")])
            for e in s.capture.elements if e.interactive or not e.group.startswith(repeated)}
    return {"route": s.route, "title": plain(s.capture.title), "headings": [[n, plain(t)] for n, t in s.capture.headings],
            "view": s.view, "empty": s.capture.empty_state, "elements": sorted(seen)}


def flows(bundle: DiscoveryBundle, screens: list[Screen]) -> list[Flow]:
    pages = {p.key: p for p in bundle.pages}
    widest: dict[tuple[str, str], Screen] = {}
    anyone: dict[str, Screen] = {}
    for s in sorted(screens, key=lambda s: -s.capture.viewport[0]):
        widest.setdefault((s.route, s.role), s)
        anyone.setdefault(s.route, s)
    out = []
    for kind, goal, page, form in _targets(bundle):
        role = _role(page, prefer_guest=kind == "sign_up")
        # A page is audited once, for the first role that reaches it.
        at = {p.key: widest.get((p.route, role)) or anyone.get(p.route) for p in bundle.pages}
        way = _path(bundle, role, page)
        steps = []
        for t in (way or [])[-(MAX_STEPS - 1):]:
            here, to = pages.get(t.from_key), pages.get(t.to_key)
            if here and to:
                steps.append(Step(here, at[here.key], t.action, _control(at[here.key], t, to), to))
        screen = at.get(page.key)
        control = _submit(screen, form)
        name = say(control) if control else form.submit.name if form and form.submit else ""
        steps.append(Step(page, screen, "Fill in the form" + (f" and press {name!r}" if name else ""), control, None))
        for step in steps:
            step.answers = measure(step, goal)
        f = Flow(f"{kind}:{page.route}"[:300], goal, role, steps, way is not None)
        facts = [VERSION, f.key, goal, role, [[x.page.route, x.action, [a["answer"] for a in x.answers], _signature(x.screen) if x.screen else None] for x in steps]]
        f.content_hash = hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest()
        out.append(f)
    return out


def keep_answers(flow: Flow, steps: list[dict[str, Any]]) -> None:
    """Takes over what the model said about the same screens. A measurement always goes first."""
    for now, old in zip(flow.steps, steps, strict=False):
        said = {a["question"]: a for a in old.get("answers", []) if a.get("by") == "model"}
        now.answers = [said.get(a["question"], a) if a["answer"] == "unknown" else a for a in now.answers]
