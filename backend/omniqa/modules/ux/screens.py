"""Reads captures: colours, distances and what a control looks like. No judgement here."""

import re
from dataclasses import dataclass
from functools import cached_property

from omniqa_contracts.quality import UxCapture, UxElement

# Phones in portrait are up to about 440 CSS px wide and the smallest tablets start at 600, so 480 separates them.
PHONE_WIDTH = 480
# The width from which common layout systems (Bootstrap lg 992, Tailwind lg 1024) show their full layout.
DESKTOP_WIDTH = 1024
# WCAG 1.4.11 Non-text Contrast asks 3:1 to tell a control from its surroundings. A filled button that passes it stands
# out; a grey or outlined one does not, and is not counted as loud.
LOUD_RATIO = 3.0
_AROUND = {"navigation", "banner", "contentinfo", "complementary"}
_TEXT_TYPES = {"", "text", "email", "tel", "url", "password", "number", "search", "date", "datetime-local", "time", "month", "week"}
DESTRUCTIVE = re.compile(r"\b(delete|remove|erase|destroy|wipe|purge|deactivate|terminate|revoke|close (my |your )?account)\b", re.I)


def _light(colour: str) -> float:
    parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (p / 12.92 if p <= 0.04045 else ((p + 0.055) / 1.055) ** 2.4 for p in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def ratio(a: str, b: str) -> float | None:
    """The contrast ratio of WCAG. None when a colour is not known."""
    if not all(re.fullmatch(r"#[0-9a-f]{6}", c or "") for c in (a, b)):
        return None
    x, y = sorted((_light(a), _light(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


def plain(text: str) -> str:
    """For comparing words: no numbers, signs or case."""
    return " ".join(re.sub(r"[^\w\s]|\d|_", " ", text.lower()).split())


def is_field(e: UxElement) -> bool:
    return e.tag in ("select", "textarea") or (e.tag == "input" and e.input_type not in ("submit", "button", "reset", "image"))


def is_text_field(e: UxElement) -> bool:
    return e.tag == "textarea" or (e.tag == "input" and e.input_type in _TEXT_TYPES)


def is_submit(e: UxElement) -> bool:
    return e.interactive and e.input_type in ("submit", "image") and bool(e.form)


def is_loud(e: UxElement) -> bool:
    """A filled button that stands out from what is around it."""
    if not e.interactive or not e.visible or e.disabled or is_field(e) or e.role in ("tab", "checkbox", "switch", "radio", "option"):
        return False
    if e.style.get("image"):
        return e.tag == "button" or e.role == "button" or is_submit(e)
    found = ratio(e.style.get("background", ""), e.style.get("surface", ""))
    return found is not None and found >= LOUD_RATIO


def same_row(a: UxElement, b: UxElement) -> bool:
    return abs((a.box[1] + a.box[3] / 2) - (b.box[1] + b.box[3] / 2)) <= 8


def gap(a: UxElement, b: UxElement) -> float:
    """Free space between two boxes, 0 when they touch."""
    dx = max(a.box[0] - (b.box[0] + b.box[2]), b.box[0] - (a.box[0] + a.box[2]), 0)
    dy = max(a.box[1] - (b.box[1] + b.box[3]), b.box[1] - (a.box[1] + a.box[3]), 0)
    return (dx**2 + dy**2) ** 0.5


def say(e: UxElement) -> str:
    return e.name or e.label or e.placeholder or e.text[:60] or f"{e.tag} without a name"


@dataclass(frozen=True)
class Screen:
    capture: UxCapture
    evidence_id: str

    @property
    def route(self) -> str:
        return self.capture.route

    @property
    def role(self) -> str:
        return self.capture.role

    @property
    def view(self) -> str:
        return f"{self.capture.viewport[0]}x{self.capture.viewport[1]}"

    @property
    def phone(self) -> bool:
        return self.capture.viewport[0] <= PHONE_WIDTH

    @property
    def desktop(self) -> bool:
        return self.capture.viewport[0] >= DESKTOP_WIDTH

    @property
    def readable(self) -> bool:
        """Only then does "it is not there" mean something."""
        return not self.capture.opaque and not self.capture.truncated

    @cached_property
    def by_ref(self) -> dict[str, UxElement]:
        return {e.ref: e for e in self.capture.elements}

    @cached_property
    def controls(self) -> list[UxElement]:
        return [e for e in self.capture.elements if e.interactive and e.visible]

    @cached_property
    def own(self) -> list[UxElement]:
        """The controls of the page itself, without navigation, header and footer."""
        return [e for e in self.controls if e.landmark not in _AROUND]

    @cached_property
    def texts(self) -> list[UxElement]:
        return [e for e in self.capture.elements if e.visible and not e.interactive and e.text]

    @cached_property
    def forms(self) -> dict[str, list[UxElement]]:
        out: dict[str, list[UxElement]] = {}
        for e in self.capture.elements:
            if e.form:
                out.setdefault(e.form, []).append(e)
        return out
