"""The main workflows of an application, read from the forms that discovery saw. Pure functions."""

import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

from omniqa_contracts.discovery import ControlInfo, FormInfo, PageState, Transition
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.outside import sends_message
from omniqa_contracts.scenario import Assertion, Fill, Step

from ..knowledge_graph.capabilities import of_form, single_object
from ..knowledge_graph.paths import area
from ..scenarios.build import (
    accepted,
    check,
    click,
    fill_form,
    go,
    login,
    no_5xx,
    no_js_error,
    submit,
    valid_value,
)
from ..scenarios.generators import _LOGOUT, GUEST, Facts, _listing, _locate, _shown_text

_WORK = {"create", "edit", "register", "other"}
MAX_CLICKS = 4


def spoken(name: str) -> str:
    return " ".join(name.split())[:80]


@dataclass(frozen=True)
class Workflow:
    """Open a page, complete its form, send it, and find the result where the application lists it."""

    facts: Facts
    page: PageState
    form: FormInfo
    feature_key: str
    label: str
    role: str | None
    changes_existing: bool  # writes over something that was there before
    shown: ControlInfo | None  # the field whose value identifies the new record
    listed: PageState | None

    @property
    def subject(self) -> str:
        return f"form.{self.page.route}.{self.form.key}"

    @property
    def area_key(self) -> str:
        return area(self.page.route)[0]

    @property
    def traceable(self) -> bool:
        """The new record can be found again, so duplicates and losses can be seen."""
        return self.shown is not None and self.listed is not None

    @property
    def value(self) -> str:
        return valid_value(self.shown) if self.shown else ""

    def open(self, role: str | None = None) -> list[Step]:
        return [login(role or self.role), go(self.page.url)]

    def fill(self, suffix: str = "") -> list[Step]:
        """`suffix` makes the values differ from those of another copy in the same scenario."""
        steps = fill_form(self.form)
        if suffix:
            for s in steps:
                if isinstance(s.do, Fill):
                    s.do = s.do.model_copy(update={"value": s.do.value.replace("{{unique}}", "{{unique}}" + suffix)})
        return steps

    def send(self, *more: Assertion, count: int = 1, accept: bool = True, setup: bool = False) -> Step:
        step = submit(self.form, no_5xx(S.CRITICAL), no_js_error(), *([accepted(self.form)] if accept else []), *more, count=count)
        step.setup = setup
        return step

    def found(self, title: str = "Look for the new record", *, suffix: str = "", setup: bool = False) -> list[Step]:
        if not self.traceable:
            return []
        value = self.value.replace("{{unique}}", "{{unique}}" + suffix)
        step = _locate(self.facts, self.listed, self.shown, value, title,
                       check("record_found", "The record can be found", severity=S.HIGH))
        step.setup = setup
        return [step]

    def only_one(self) -> list[Step]:
        if not self.traceable:
            return []
        return [_locate(self.facts, self.listed, self.shown, self.value, "Count the records", check(
            "record_count", "Exactly one record exists", severity=S.HIGH, op="lte", number=1), on_page=False)]

    def complete(self, suffix: str = "") -> list[Step]:
        return [*self.fill(suffix), self.send(), *self.found(suffix=suffix)]


def main_workflows(facts: Facts) -> list[Workflow]:
    out: dict[str, Workflow] = {}
    done = set()
    for page in facts.pages:
        if not facts.usable(page) or (page.status or 200) >= 400:
            continue
        for form in page.forms:
            identity = (form.purpose, form.method, form.action, tuple(c.field_name or c.name for c in form.fields))
            if form.purpose not in _WORK or form.submit is None or not form.fields or identity in done:
                continue
            done.add(identity)
            if sends_message("POST", form.action or page.route) or sends_message("POST", form.submit.name):
                continue  # doing this again and again could reach real people
            offer = of_form(form, page.route)
            found = _shown_text(form) if form.purpose == "create" and not single_object(page.route) else None
            existing = (single_object(page.route) or form.purpose == "edit" or "{" in page.route
                        or re.search(r"setting|profile|account", page.route) is not None)
            name = offer.name if offer else f"{form.name or form.submit.name or form.purpose} on {area(page.route)[1]}"
            w = Workflow(facts, page, form, offer.key if offer else area(page.route)[0], spoken(name), facts.role_for(page),
                         existing, found[1] if found else None, _listing(facts, page) if found else None)
            out.setdefault(w.subject, w)
    return list(out.values())


def other_roles(w: Workflow) -> list[str]:
    """Who else can open the page, ordinary people first."""
    reached = w.facts.reached[w.page.route]
    return [r for r in sorted(w.facts.roles, key=lambda r: r in w.facts.admins) if r in reached and r != w.role]


def sign_out_control(w: Workflow) -> ControlInfo | None:
    return next((c for p in [w.page, *w.facts.pages] if w.role in p.roles for c in p.controls if _LOGOUT.search(c.name)), None)


def route_pattern(route: str) -> str:
    return "/".join("[^/?#]+" if "{" in s else re.escape(s) for s in route.rstrip("/").split("/")) + r"/?(?:[?#]|$)"


def way_by_links(facts: Facts, page: PageState, role: str | None) -> list[Step] | None:
    """The shortest way from the first page to `page` by the links and buttons that discovery used."""
    who = role or GUEST
    states = {p.key: p for p in facts.bundle.pages}
    first = next((p for p in facts.bundle.pages if p.route == "/" and who in (p.roles or [GUEST])), None)
    if first is None or first.route == page.route:
        return None
    ways: dict[str, list[Transition]] = {}
    for t in facts.bundle.transitions:
        if t.target and t.role == who and t.from_key in states and t.to_key in states and not _LOGOUT.search(t.target.name or t.action):
            ways.setdefault(states[t.from_key].route, []).append(t)
    queue: deque[tuple[str, list[Transition]]] = deque([(first.route, [])])
    seen = {first.route}
    while queue:
        route, path = queue.popleft()
        if route == page.route:
            steps = [login(role), go(first.url)]
            for i, t in enumerate(path):
                last = i == len(path) - 1
                there = check("url_matches", f"It leads to {page.route}", value=route_pattern(page.route))
                steps.append(click(t.target, f"Use {spoken(t.target.name or t.target.text or t.action or 'the link')}",
                                   no_5xx(), *([there] if last else [])))
            return steps
        if len(path) >= MAX_CLICKS:
            continue
        for t in ways.get(route, ()):
            to = states[t.to_key].route
            if to not in seen:
                seen.add(to)
                queue.append((to, [*path, t]))
    return None


def pairs(flows: list[Workflow]) -> Iterator[tuple[Workflow, Workflow, str, int | None]]:
    """(a, b, why they share data, index of the field of b that takes a record of a)"""
    from .objectives import words

    generic = {"name", "title", "description", "email", "password", "note", "notes", "comment", "date", "status", "type", "id",
               "price", "amount", "quantity", "address", "phone"}
    calls: dict[str, set[str]] = {}
    for f in {w.page.key: w for w in flows}.values():
        calls[f.page.route] = {area(r.route)[0] for r in f.facts.bundle.requests if r.page_key == f.page.key}
    for a in flows:
        if not a.traceable or a.changes_existing:
            continue
        noun = words(a.area_key.removeprefix("area.").split("/")[-1])
        for b in flows:
            if a is b or a.area_key == b.area_key or b.changes_existing or a.role != b.role:
                continue
            uses = next((i for i, c in enumerate(b.form.fields) if noun.keys() & words(f"{c.field_name or ''} {c.name}").keys()), None)
            if uses is not None:
                field = b.form.fields[uses]
                yield (a, b, f"“{b.label}” has the field “{spoken(field.name or field.field_name or '')}”, which takes what “{a.label}” makes",
                       uses if field.kind == "select" else None)
                continue
            if a.area_key in calls[b.page.route]:
                yield a, b, f"the page of “{b.label}” reads data of “{a.label}”", None
                continue
            same = {c.field_name for c in a.form.fields if c.field_name} & {c.field_name for c in b.form.fields if c.field_name}
            if same := sorted(x for x in same if x.lower() not in generic):
                yield a, b, f"both have the field “{same[0]}”", None
