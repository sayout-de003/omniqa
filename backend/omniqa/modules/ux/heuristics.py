"""Usability checks on captures. Every rule names its criterion, its source and why it matters to a person.

A rule that is not sure stays silent. Its class says how far the evidence carries:
  broken       something is objectively wrong; it becomes an ordinary defect that still has to be reproduced
  concern      a well-supported usability problem
  improvement  advice; it never counts as a defect
"""

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Literal

from omniqa_contracts.enums import Severity as S
from omniqa_contracts.quality import UxElement, UxInteraction

from .screens import (
    DESTRUCTIVE,
    Screen,
    gap,
    is_field,
    is_loud,
    is_submit,
    is_text_field,
    plain,
    same_row,
    say,
)

# A person can go through a list of this length in one sitting. What is left out is counted and named.
MAX_FINDINGS = 15
# WCAG 2.5.8 Target Size (Minimum), AA: 24 by 24 CSS px, or enough room around it.
TARGET = 24
# Lighthouse's "legible font sizes" audit: text below 12 px is too small, and at least 60% of a phone page should be larger.
SMALL_TEXT, SMALL_SHARE = 12, 0.4
# WCAG 1.4.8 Visual Presentation (AAA) names 80 characters per line. The capture only gives an average, so there is a margin.
LONG_LINE = 100
# Two filled buttons are an ordinary pair ("Save" and "Save and add another"). From three on none of them leads.
COMPETING = 3
# Buttons of one group usually stand 8 to 24 px apart; buttons of neighbouring cards are separated by both cards' padding.
CLUSTER_GAP = 32


@dataclass(frozen=True)
class Rule:
    key: str
    kind: Literal["broken", "concern", "improvement"]
    criterion: str
    why: str
    fix: str
    severity: S = S.LOW
    confidence: Literal["medium", "low"] = "medium"


@dataclass
class Hit:
    screen: Screen
    refs: list[str]
    measured: str
    screenshot_id: str | None = None  # of the interaction, else the screen's own


@dataclass
class Issue:
    rule: Rule
    subject: str  # keeps two different problems of one rule apart
    title: str
    hits: list[Hit] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"ux:{self.rule.key}" + (f":{self.subject}" if self.subject else "")


Found = tuple[str, str, str, list[str], str]  # rule key, subject, title, refs, what was measured

RULES = {r.key: r for r in (
    Rule("primary_hidden", "concern", "Nielsen 1, visibility of system status; 6, recognition rather than recall",
         "Someone who filled in the form cannot see how to send it.", "Show the button that sends the form, on every screen size.", S.MEDIUM),
    Rule("competing_actions", "improvement", "Nielsen 8, aesthetic and minimalist design",
         "When several actions are equally loud, nobody can see which one is the usual next step.",
         "Fill only the main action. Give the others an outline or plain text."),
    Rule("destructive_like_main", "concern", "Nielsen 5, error prevention",
         "A person in a hurry can press the button that destroys something instead of the one next to it.",
         "Give the destructive action its own look and move it away from the main action.", S.MEDIUM),
    Rule("destructive_unconfirmed", "concern", "Nielsen 5, error prevention; related: WCAG 3.3.4 Error Prevention",
         "One slip of the finger destroys something without a question.", "Ask before it happens, or offer to undo it.", S.MEDIUM),
    Rule("vague_link", "concern", "WCAG 2.4.4 Link Purpose (In Context); Nielsen 2, match with the real world",
         "The words do not say where the link leads. People who scan the page or use a screen reader's list of links cannot choose.",
         "Name the destination or the action in the link itself."),
    Rule("generic_submit", "improvement", "Nielsen 2, match with the real world; related: WCAG 2.4.6 Headings and Labels",
         "\"Submit\" describes what the browser does and not what the person gets.", "Name the result, such as \"Create account\"."),
    Rule("unlabeled_control", "broken", "WCAG 4.1.2 Name, Role, Value; Nielsen 6, recognition rather than recall",
         "Nothing says what the control does, neither on the screen nor to a screen reader.", "Give it a visible or an accessible name.", S.MEDIUM),
    Rule("placeholder_only", "concern", "WCAG 3.3.2 Labels or Instructions; Nielsen 6, recognition rather than recall",
         "The hint disappears with the first letter. Whoever is interrupted or checks the form no longer knows what belongs where.",
         "Put a label beside or above each field that stays there.", S.MEDIUM),
    Rule("refused_silently", "concern", "WCAG 3.3.1 Error Identification; Nielsen 1, visibility of system status",
         "The person presses the button, nothing happens, and nothing says why.", "Say beside the field what is missing and move the focus there.", S.MEDIUM),
    Rule("error_vague", "concern", "WCAG 3.3.1 Error Identification and 3.3.3 Error Suggestion; Nielsen 9, help users recover from errors",
         "The message does not say which field is wrong or what to do, so the person has to guess.",
         "Name the field, say what is wrong with it and what would be right.", S.MEDIUM),
    Rule("error_not_in_words", "concern", "WCAG 3.3.1 Error Identification",
         "The field is only marked. Nobody is told what is wrong, and a colour alone is not seen by everyone.",
         "Add a sentence beside the field.", S.MEDIUM),
    Rule("error_out_of_view", "concern", "Nielsen 1, visibility of system status; related: WCAG 3.3.1 Error Identification",
         "The message appears where the person is not looking. To them, nothing happened.",
         "Move the focus to the first wrong field or to the message.", S.MEDIUM),
    Rule("technical_text", "broken", "Nielsen 9, help users recover from errors", "The person sees the inside of the program and learns nothing they can use.",
         "Say in plain words what happened and what to do next. Keep the technical text in the log.", S.MEDIUM),
    Rule("looks_clickable", "concern", "Nielsen 4, consistency and standards; 1, visibility of system status",
         "The hand cursor promises an action. The person presses it and wonders whether the page is broken.",
         "Make it work, or remove the hand cursor."),
    Rule("empty_unexplained", "concern", "Nielsen 1, visibility of system status",
         "An empty list without a word looks like a page that failed to load.", "Say that there is nothing yet, and how the first entry gets there."),
    Rule("empty_no_next_step", "improvement", "Nielsen 10, help and documentation", "The person learns that nothing is here, but not what to do about it.",
         "Offer the action that creates the first entry, or say where entries come from."),
    Rule("small_targets", "concern", "WCAG 2.5.8 Target Size (Minimum)", "On a phone, a finger easily misses the control or hits its neighbour.",
         "Make the control at least 24 by 24 px, or leave that much room around it."),
    Rule("lost_on_phone", "concern", "Nielsen 7, flexibility and efficiency of use; related: WCAG 1.4.10 Reflow",
         "On a phone the person cannot do what the same page offers on a computer.", "Keep the action on small screens, if need be in a menu.", S.MEDIUM),
    Rule("small_text", "concern", "Lighthouse, legible font sizes", "Most of the text on a phone can only be read by zooming in.", "Use at least 12 px, better 16 px, for running text."),
    Rule("long_lines", "improvement", "WCAG 1.4.8 Visual Presentation (AAA)", "In very long lines the eye loses the start of the next line.", "Limit the width of running text to about 80 characters."),
    Rule("inconsistent_words", "concern", "WCAG 3.2.4 Consistent Identification; Nielsen 4, consistency and standards",
         "The same destination has different names, so people think there are two.", "Use one name for it everywhere."),
    Rule("two_words", "improvement", "Nielsen 4, consistency and standards", "Two words for one action make people wonder whether they differ.", "Choose one of them."),
    Rule("navigation_order", "concern", "WCAG 3.2.3 Consistent Navigation", "People find an entry by its place. When it moves, they have to read the menu again.", "Keep the order of the menu on every page."),
    Rule("button_order", "concern", "Nielsen 4, consistency and standards; 5, error prevention",
         "The button that saves is where the button that cancels was on another page, so habit leads to the wrong one.", "Use one order for these two buttons."),
    Rule("asks_again", "concern", "WCAG 3.3.7 Redundant Entry; Nielsen 6, recognition rather than recall",
         "The person is signed in, and still has to type in what the application should know.", "Fill the field in and let the person change it.", confidence="low"),
    Rule("required_unmarked", "concern", "WCAG 3.3.2 Labels or Instructions", "The person learns only from an error which fields they may not skip.", "Mark the required or the optional fields."),
    Rule("dead_end", "concern", "Nielsen 3, user control and freedom", "There is nothing to press on this page. Without the browser's Back button the visit ends here.", "Offer a way on, at least to the start page."),
    Rule("unclear_location", "concern", "WCAG 2.4.2 Page Titled; Nielsen 1, visibility of system status; related: WCAG 2.4.8 Location",
         "Nothing on the page says where the person is, and neither does the browser tab.", "Give each page its own title and heading, and mark the current entry of the menu."),
)}

TECHNICAL = re.compile(
    r"\[object Object\]|Traceback \(most recent call last\)|\bSQLSTATE\b|\bORA-\d{4,}|\b(?:Uncaught )?(?:Type|Reference|Syntax|Range)Error: |"
    r"\b(?:\w+\.)+\w*(?:Exception|Error)\b(?=:| at |$)|\bat [\w$.<>]+ ?\([^()\s]+:\d+(?::\d+)?\)|\bCannot read propert(?:y|ies) of (?:undefined|null)|"
    r"\bundefined is not (?:a function|an object)|\bduplicate key value violates|\bsyntax error at or near\b|\bNullPointerException\b")
GENERIC_ERROR = re.compile(
    r"^(an? )?(unknown |unexpected |validation )?(error|failure)( occurred| has occurred)?$|^(invalid|wrong|bad)( (input|value|data|form|request|entry|field))?$|"
    r"^(oops|sorry)?,? ?(something|an error) (went wrong|occurred).{0,40}$|^(please )?(try again|check your (input|entries|data)).{0,20}$|"
    r"^(form|submission|request) (is )?(invalid|failed)$|^error \w{0,6}$", re.I)
VAGUE_LINK = {"click here", "here", "click", "this link", "link", "press here", "tap here"}
_CANCEL = re.compile(r"^(cancel|back|close|discard|abbrechen|annuler|cancelar|annulla)$", re.I)
_OPENER = re.compile(r"\b(menu|more|options|actions|filters?|navigation|toggle)\b|^[^\w]{1,3}$", re.I)
_SAME_ACTION = (("sign in", {"sign in", "signin", "log in", "login"}), ("sign out", {"sign out", "signout", "log out", "logout"}))
_KNOWN = {"email", "name", "given-name", "family-name", "tel"}
# Forms about somebody else, who is not known yet.
_OTHERS = re.compile(r"\b(new|add|create|invite|import|customer|client|contact|member|user|employee|patient|guest|recipient|supplier|lead|people)s?\b", re.I)
_YOURS = re.compile(r"^your (e-?mail|(full |first |last )?name|phone)\b", re.I)


def _quote(names: Iterable[str], most: int = 5) -> str:
    every = list(dict.fromkeys(names))
    return ", ".join(f"\"{n[:60]}\"" for n in every[:most]) + (f" and {len(every) - most} more" if len(every) > most else "")


# ---------------------------------------------------------------- one screen
def primary_action(s: Screen) -> Iterator[Found]:
    if not s.readable:
        return
    for members in s.forms.values():
        fields = [e for e in members if e.visible and is_field(e) and not e.disabled]
        if len(fields) < 2 or not any(e.required for e in fields) or any(e.input_type == "search" for e in fields):
            continue  # a filter or a search may work without a button
        buttons = [e for e in members if e.interactive and not is_field(e)]
        if any(e.visible for e in buttons) or any(is_loud(e) or e.tag == "button" for e in s.own if not e.form):
            continue
        hidden = [e for e in buttons if is_submit(e)]
        names = _quote(say(e) for e in fields)
        yield ("primary_hidden", s.route, f"The form on {s.route} has no visible button to send it", [e.ref for e in (hidden or fields)][:5],
               f"The fields {names} are visible. " + (f"The button {say(hidden[0])!r} exists but is hidden." if hidden else "No button is."))


def loud_actions(s: Screen) -> Iterator[Found]:
    loud = [e for e in s.own if is_loud(e) and not e.current and plain(e.name)]
    left = [e for e in loud if not e.group.startswith(("toolbar", "tablist", "radiogroup", "menu"))]
    while left:
        cluster, queue = [], [left.pop(0)]
        while queue:
            e = queue.pop()
            cluster.append(e)
            near = [x for x in left if x.group == e.group and same_row(x, e) and gap(x, e) <= CLUSTER_GAP
                    and x.style.get("background") == e.style.get("background")]
            left = [x for x in left if x not in near]
            queue += near
        names = {plain(e.name) for e in cluster}
        if len(names) >= COMPETING:
            yield ("competing_actions", s.route, f"{len(names)} actions on {s.route} are equally prominent", [e.ref for e in cluster],
                   f"{_quote(e.name for e in cluster)} stand side by side and are all filled with {cluster[0].style.get('background')}.")
    for d in loud:
        if d.landmark == "dialog" or not DESTRUCTIVE.search(d.name):
            continue  # in a question about deleting, deleting is the main action
        for o in loud:
            if (o is not d and not DESTRUCTIVE.search(o.name) and o.group == d.group and gap(o, d) < TARGET and same_row(o, d)
                    and all(o.style.get(k) == d.style.get(k) for k in ("background", "color"))):
                yield ("destructive_like_main", plain(d.name), f"{d.name!r} looks like the action next to it", [d.ref, o.ref],
                       f"{d.name!r} and {o.name!r} have the same colours ({d.style.get('background')}) and are {gap(o, d):.0f} px apart.")
                break


def names_of_controls(s: Screen) -> Iterator[Found]:
    vague: dict[str, list[UxElement]] = defaultdict(list)
    for e in s.own:
        if (e.tag == "a" or e.role == "link") and plain(e.name) in VAGUE_LINK:
            vague[plain(e.name)].append(e)
        elif is_submit(e) and plain(e.name) == "submit":
            yield ("generic_submit", "", "Buttons say \"Submit\" instead of what they do", [e.ref], f"The button is called {e.name!r}.")
    for name, found in vague.items():
        yield ("vague_link", name, f"Links are called {found[0].name!r}", [e.ref for e in found], f"{len(found)} link(s) with these words.")
    bare = [e for e in s.controls if (e.tag in ("a", "button", "input", "select", "textarea") or e.role in ("button", "link"))
            and not (e.name or e.text or e.label or e.placeholder or e.help_text)]
    if bare:
        yield ("unlabeled_control", "", "Controls have no name", [e.ref for e in bare],
               f"{len(bare)} control(s) without a name, for example a {bare[0].tag} at {bare[0].box[0]:.0f},{bare[0].box[1]:.0f}.")


def form_fields(s: Screen) -> Iterator[Found]:
    for members in s.forms.values():
        fields = [e for e in members if e.visible and is_field(e) and not e.disabled]
        text = [e for e in fields if is_text_field(e) and e.input_type != "search"]
        bare = [e for e in text if e.placeholder and not e.label]
        if len(text) >= 2 and bare:  # one field beside its button explains itself
            yield ("placeholder_only", "", "Fields are only named by a hint inside them", [e.ref for e in bare],
                   f"{_quote(e.placeholder for e in bare)} have no visible label.")
        plain_fields = [e for e in fields if e.input_type not in ("checkbox", "radio")]
        must = [e for e in plain_fields if e.required]
        if must and len(must) < len(plain_fields) and not any(e.marked for e in fields):
            yield ("required_unmarked", "", "Forms do not say which fields are required", [e.ref for e in must],
                   f"{_quote(say(e) for e in must)} are required, {_quote(say(e) for e in plain_fields if not e.required)} are not. The form shows no difference.")
        about = " ".join([s.route, *(t for _, t in s.capture.headings), *(e.name for e in members if e.interactive and not is_field(e))])
        if s.role != "guest" and not any(e.input_type in ("password", "search") for e in fields):
            again = [e for e in text if not e.filled and (_YOURS.search(e.label) or (e.autocomplete in _KNOWN and not _OTHERS.search(about)))]
            if again:
                yield ("asks_again", "", "Forms ask signed-in people for their own details", [e.ref for e in again],
                       f"{_quote(say(e) for e in again)} are empty although the visitor is signed in as {s.role}.")


def _answer(s: Screen, i: UxInteraction) -> Iterator[Found]:
    button = s.by_ref[i.ref]
    where = f"the form of {say(button)!r} on {s.route}"
    refs = [i.ref, *i.invalid_refs]
    if i.outcome == "silent":
        why = f" The server refused it with status {i.status}." if i.status else ""
        yield ("refused_silently", f"{s.route}:{plain(say(button))}", f"Nothing says why {where} was not sent", refs,
               f"With a required field left empty, pressing {say(button)!r} changed nothing on the screen.{why}")
    if i.outcome != "messages":
        return
    words = [m for m in i.messages if plain(m.text)]
    said = _quote((m.text for m in words), 3)
    if not words:
        yield ("error_not_in_words", f"{s.route}:{plain(say(button))}", f"Errors in {where} are only marked, not explained", refs,
               f"{len(i.invalid_refs)} field(s) were marked as wrong, and no text appeared.")
        return
    if not any(m.in_view for m in words) and i.focus_ref is None:
        yield ("error_out_of_view", f"{s.route}:{plain(say(button))}", f"The error of {where} appears outside the visible part", refs,
               f"{said} appeared, but the page neither scrolled there nor moved the focus.")
    labels = {w for e in s.forms.get(button.form or "", []) if is_field(e) for w in plain(f"{e.label} {e.name} {e.placeholder}").split() if len(w) > 2}
    names_it = any(m.ref or labels & set(plain(m.text).split()) for m in words) or bool(i.invalid_refs)
    generic = all(GENERIC_ERROR.match(m.text.strip(" .!:*")) for m in words)
    if generic:
        yield ("error_vague", f"{s.route}:{plain(say(button))}", f"The error of {where} does not help", refs,
               f"It says only {said}" + (" and names no field." if not names_it else ", without what would be right."))


def interactions(s: Screen) -> Iterator[Found]:
    for i in s.capture.interactions:
        e = s.by_ref.get(i.ref)
        if e is None:
            continue
        if i.kind == "empty_submit":
            yield from _answer(s, i)
        elif i.kind == "click" and i.outcome == "silent":
            yield ("looks_clickable", f"{s.route}:{plain(e.text)[:60]}", f"{e.text[:60]!r} on {s.route} looks clickable but does nothing", [e.ref],
                   "It shows the hand cursor. Two clicks, the second on a fresh page, changed nothing and sent no request.")
        elif i.kind == "destructive" and i.outcome == "unconfirmed":
            yield ("destructive_unconfirmed", plain(e.name), f"{e.name!r} acts without asking", [e.ref],
                   "Pressing it tried to send the request at once. No question and no way to undo it appeared. The request was held back.")


def technical_text(s: Screen) -> Iterator[Found]:
    said = [(e.ref, e.text) for e in s.texts] + [(i.ref, m.text) for i in s.capture.interactions for m in i.messages]
    found = [(ref, m[0]) for ref, text in said if (m := TECHNICAL.search(text))]
    if found:
        yield ("technical_text", s.route, f"{s.route} shows technical error text", [ref for ref, _ in found], f"The page says {_quote(t for _, t in found)}.")


def empty_state(s: Screen) -> Iterator[Found]:
    c = s.capture
    if not c.empty_state or not s.readable:
        return
    if not c.empty_text:
        yield ("empty_unexplained", s.route, f"The empty list on {s.route} says nothing", [], "A table with a head and no rows, and no text about it.")
    elif not [e for e in s.own if not e.disabled]:
        yield ("empty_no_next_step", s.route, f"The empty list on {s.route} offers no next step", [], f"The page says \"{c.empty_text[:120]}\" and has no control apart from its navigation.")


def _too_small(s: Screen) -> list[UxElement]:
    targets = [e for e in s.controls if e.box[2] > 0 and e.box[3] > 0]
    small = {e.ref for e in targets if min(e.box[2], e.box[3]) < TARGET}

    def centre(e: UxElement) -> tuple[float, float]:
        return e.box[0] + e.box[2] / 2, e.box[1] + e.box[3] / 2

    out = []
    for e in targets:
        # A link in a sentence and the browser's own check boxes are exceptions of the criterion.
        if e.ref not in small or e.inline or e.disabled or e.input_type in ("checkbox", "radio", "range", "file"):
            continue
        # Another control for the same thing that is large enough is an exception too.
        if any(o.ref not in small and ((e.href and o.href == e.href) or (plain(e.name) and plain(o.name) == plain(e.name))) for o in targets):
            continue
        x, y = centre(e)
        for o in targets:
            if o is e:
                continue
            if o.ref in small:
                ox, oy = centre(o)
                close = (x - ox) ** 2 + (y - oy) ** 2 < TARGET**2
            else:
                dx, dy = max(o.box[0] - x, x - o.box[0] - o.box[2], 0), max(o.box[1] - y, y - o.box[1] - o.box[3], 0)
                close = dx**2 + dy**2 < (TARGET / 2) ** 2
            if close:
                out.append(e)
                break
    return out


def on_a_phone(s: Screen) -> Iterator[Found]:
    if not s.phone:
        return
    if small := _too_small(s):
        e = min(small, key=lambda x: min(x.box[2], x.box[3]))
        yield ("small_targets", "", "Controls are too small and too close together on a phone", [x.ref for x in small],
               f"{len(small)} control(s) below {TARGET} by {TARGET} px without room around them. The smallest is {say(e)!r} with {e.box[2]:.0f} by {e.box[3]:.0f} px.")
    sizes = [(e, float(e.style.get("font_size") or 0)) for e in s.texts]
    total = sum(len(e.text) for e, size in sizes if size)
    tiny = [e for e, size in sizes if 0 < size < SMALL_TEXT]
    if total >= 200 and (share := sum(len(e.text) for e in tiny) / total) > SMALL_SHARE:
        yield ("small_text", "", "Most text is too small on a phone", [e.ref for e in tiny], f"{share:.0%} of the text is smaller than {SMALL_TEXT} px.")


def reading(s: Screen) -> Iterator[Found]:
    wide = [e for e in s.texts if (e.line_chars or 0) > LONG_LINE]
    if wide and s.desktop:
        yield ("long_lines", "", "Lines of text are very long", [e.ref for e in wide], f"Up to {max(e.line_chars for e in wide):.0f} characters per line at {s.view}.")


def dead_end(s: Screen) -> Iterator[Found]:
    if s.readable and not s.controls and s.capture.text_excerpt.strip():
        yield ("dead_end", s.route, f"There is no way on from {s.route}", [], "The page has no link, button or field.")


# ---------------------------------------------------------------- several screens
Many = Iterator[tuple[Screen, Found]]


def _groups(screens: list[Screen]) -> Iterator[list[Screen]]:
    """What one person sees on one device."""
    out: dict[tuple[str, tuple[int, int]], list[Screen]] = defaultdict(list)
    for s in screens:
        out[s.role, s.capture.viewport].append(s)
    yield from out.values()


def lost_on_phone(screens: list[Screen]) -> Many:
    phones = {(s.route, s.role): s for s in screens if s.phone}
    for wide in screens:
        small = phones.get((wide.route, wide.role))
        if not wide.desktop or small is None or not wide.readable or not small.readable:
            continue
        if any(not is_field(e) and (not e.name or _OPENER.search(e.name)) for e in small.own):
            continue  # it may be one tap away
        names = [plain(e.name) for e in small.controls]
        targets = {e.href for e in small.controls if e.href}
        before = {plain(e.name) for e in wide.controls}
        if any(is_loud(e) and plain(e.name) not in before for e in small.own):
            continue  # the main action has another name there
        lost = [e for e in wide.own if (is_loud(e) or is_submit(e)) and plain(e.name) and e.landmark != "dialog" and e.href not in targets
                and not any(n and (n in plain(e.name) or plain(e.name) in n) for n in names)]
        if lost:
            hidden = [x.ref for x in small.capture.elements if x.interactive and not x.visible and plain(x.name) in {plain(e.name) for e in lost}]
            yield small, ("lost_on_phone", wide.route, f"{_quote(e.name for e in lost)} on {wide.route} is missing on a phone", hidden,
                          f"At {wide.view} the page offers {_quote(e.name for e in lost)}. At {small.view} it is not visible, and no menu is there.")


def _entries(s: Screen) -> dict[str, UxElement]:
    """Links of the navigation by destination. Addresses with a query can lead to different things."""
    out: dict[str, UxElement] = {}
    for e in s.controls:
        if e.landmark in ("navigation", "banner", "contentinfo") and e.href not in ("", "/") and not e.href.endswith("?"):
            out.setdefault(e.href, e)
    return out


def same_words(screens: list[Screen]) -> Many:
    for group in _groups(screens):
        called: dict[str, dict[str, list[tuple[Screen, UxElement]]]] = defaultdict(lambda: defaultdict(list))
        for s in group:
            seen: dict[str, set[str]] = defaultdict(set)
            for e in s.controls:
                seen[e.href].add(plain(e.name))
            for href, e in _entries(s).items():
                if plain(e.name) and len(seen[href]) == 1:  # a page may offer one destination in two ways on purpose
                    called[href][plain(e.name)].append((s, e))
        for href, names in called.items():
            words = list(names)
            if len(words) < 2 or any(a != b and a in b for a in words for b in words):
                continue
            shown = _quote(found[0][1].name for found in names.values())
            for found in names.values():
                for s, e in found:
                    yield s, ("inconsistent_words", href, f"The link to {href} has different names: {shown}", [e.ref], f"Here it is called {e.name!r}.")
    for action, words in _SAME_ACTION:
        used: dict[str, list[tuple[Screen, UxElement]]] = defaultdict(list)
        for s in screens:
            for e in s.controls:
                if (name := plain(e.name)) in words:
                    used[name.replace("signin", "sign in").replace("signout", "sign out").replace("login", "log in").replace("logout", "log out")].append((s, e))
        if len(used) > 1:
            for name, found in used.items():
                for s, e in found:
                    yield s, ("two_words", action, f"Two words are used for one action: {_quote(sorted(used))}", [e.ref], f"Here it is called {name!r}.")


def same_places(screens: list[Screen]) -> Many:
    for group in _groups(screens):
        reference: list[str] = []
        first: Screen | None = None
        for s in group:
            order = [h for h, e in _entries(s).items() if e.landmark == "navigation"]
            if first is None:
                reference, first = order, s if order else None
                continue
            both = [h for h in reference if h in order]
            here = [h for h in order if h in reference]
            if len(both) >= 3 and both != here:
                links = _entries(s)
                yield s, ("navigation_order", "", "The menu changes its order between pages", [links[h].ref for h in here],
                          f"On {first.route}: {', '.join(both[:8])}. Here: {', '.join(here[:8])}.")
        sides: dict[bool, list[tuple[Screen, UxElement, UxElement]]] = defaultdict(list)
        for s in group:
            for cancel in (e for e in s.own if _CANCEL.match(e.name.strip())):
                send = next((e for e in s.own if is_submit(e) and e.group == cancel.group and same_row(e, cancel) and e is not cancel), None)
                if send:
                    sides[send.box[0] < cancel.box[0]].append((s, send, cancel))
        if len(sides) == 2:
            for sent_first, found in sides.items():
                for s, send, cancel in found:
                    a, b = (send, cancel) if sent_first else (cancel, send)
                    yield s, ("button_order", "", "The order of the main and the cancel button changes between pages", [a.ref, b.ref], f"Here it is {a.name!r}, then {b.name!r}.")


def _marked(s: Screen) -> bool:
    links = [e for e in s.controls if e.landmark == "navigation"]
    if any(e.current for e in s.controls):
        return True
    here = [e for e in links if e.href == s.route]
    looks = defaultdict(int)
    for e in links:
        looks[tuple(e.style.get(k) for k in ("color", "background", "font_weight", "decoration", "border"))] += 1
    return any(looks[tuple(e.style.get(k) for k in ("color", "background", "font_weight", "decoration", "border"))] * 2 < len(links) for e in here)


def location(screens: list[Screen]) -> Many:
    routes: dict[str, set[str]] = defaultdict(set)
    for s in screens:
        routes[s.capture.title].add(s.route)
    for s in screens:
        # Three pages with one title: a title that belongs to the site and not to the page.
        shared = not s.capture.title or len(routes[s.capture.title]) >= 3
        if shared and s.route != "/" and s.readable and not s.capture.headings and not _marked(s):
            yield s, ("unclear_location", "", "Pages do not say where the visitor is", [],
                      f"The title is {s.capture.title!r}, as on {len(routes[s.capture.title]) - 1} other pages. There is no heading and no marked menu entry.")


ONE: tuple[Callable[[Screen], Iterator[Found]], ...] = (
    primary_action, loud_actions, names_of_controls, form_fields, interactions, technical_text, empty_state, on_a_phone, reading, dead_end)
SEVERAL: tuple[Callable[[list[Screen]], Many], ...] = (lost_on_phone, same_words, same_places, location)
_ORDER = {"broken": 0, "concern": 1, "improvement": 2}
_SEVERE = [S.CRITICAL, S.HIGH, S.MEDIUM, S.LOW, S.INFO]


def review(screens: list[Screen], *, skip: Callable[[str, str], bool] = lambda rule, route: False) -> list[Issue]:
    """One issue per problem, with every screen that shows it, the most important first. `skip` leaves out what another
    audit has reported for a route already."""
    out: dict[str, Issue] = {}

    def add(s: Screen, found: Found) -> None:
        key, subject, title, refs, measured = found
        if skip(key, s.route):
            return
        issue = Issue(RULES[key], subject, title)
        issue = out.setdefault(issue.key, issue)
        if (known := next((h for h in issue.hits if h.screen is s), None)) is not None:
            known.refs += [r for r in refs if r not in known.refs]
            return
        shot = next((i.screenshot_evidence_id for i in s.capture.interactions if refs and i.ref == refs[0]), None)
        issue.hits.append(Hit(s, list(refs), measured, shot))

    for s in screens:
        for check in ONE:
            for found in check(s):
                add(s, found)
    for many in SEVERAL:
        for s, found in many(screens):
            add(s, found)
    return sorted(out.values(), key=lambda i: (_ORDER[i.rule.kind], _SEVERE.index(i.rule.severity), -len({h.screen.route for h in i.hits}), i.key))
