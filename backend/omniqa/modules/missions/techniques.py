"""Ideas worth trying, made without a model. Pure functions.

An idea says what should hold (`expect`) and what may be wrong (`doubt`). Steps that only prepare the situation are marked
`setup`, so that a problem there blocks the scenario and is not mistaken for the thing that is being tested.
"""

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from omniqa_contracts.discovery import ControlInfo, PageState
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.outside import moves_money, sends_message
from omniqa_contracts.quality import Persona
from omniqa_contracts.scenario import (
    Conditions,
    GoBack,
    Login,
    Press,
    Reload,
    ScenarioSpec,
    Step,
    UseSession,
)

from ..knowledge_graph.capabilities import of_control
from ..knowledge_graph.paths import area
from ..scenarios.build import (
    check,
    click,
    fill_form,
    fill_step,
    go,
    is_number,
    is_quantity,
    is_text,
    login,
    no_5xx,
    no_js_error,
    request,
    slug,
    spec,
)
from ..scenarios.generators import GUEST, Facts, _locate
from .workflows import (
    Workflow,
    main_workflows,
    other_roles,
    pairs,
    sign_out_control,
    spoken,
    way_by_links,
)

PREFIX = "mission."
MAX_PAIRS = 40
_HARMLESS = {"create", "search", "export", "print", "edit", "import", "upload"}


@dataclass
class Idea:
    strategy: str
    technique: str
    subject: str  # what it is about: a workflow, an address, a rule or a scenario. The key in exploration memory
    expect: str
    doubt: str
    why: str
    feature_keys: tuple[str, ...]
    spec: ScenarioSpec
    impact: float = 0.5  # how bad it would be, 0..1
    persona: str | None = None
    scenario_id: str | None = None  # a scenario that exists already
    author: str = "system"
    last_status: str | None = None  # of an existing scenario
    answers: str | None = None  # id of the person's idea that it was written for
    reasons: list[str] = field(default_factory=list)


def idea(strategy: str, technique: str, w: Workflow, expect: str, doubt: str, why: str, steps: list[Step], *, impact: float = 0.6,
         category: T = T.EXPLORATORY, persona: str | None = None, features: tuple[str, ...] = (), key: str = "",
         role: str | None = None, **kw: Any) -> Idea:
    name = f"{PREFIX}{technique}.{key or w.subject}"
    if len(name) > 300:  # the end is what tells two long names apart
        name = f"{name[:283]}.{hashlib.sha256(name.encode()).hexdigest()[:16]}"
    s = spec(name, expect, category, steps, feature_key=w.feature_key, user_role=role or w.role, mutates_state=True,
             **{"destructive": w.changes_existing, "risk": S.HIGH if impact >= 0.7 else S.MEDIUM, "priority": 3} | kw,
             objective=expect, hypothesis=doubt, technique=technique, persona=persona)
    return Idea(strategy, technique, w.subject, expect, doubt, why, (w.feature_key, w.area_key, *features), s, impact, persona)


def _step(title: str, do: Any, *asserts: Any, **kw: Any) -> Step:
    return Step(title=title, do=do, assertions=list(asserts), **kw)


def _main() -> Step:
    return _step("Return to the first tab", UseSession(name="main"))


def _second(w: Workflow, *, tab: bool) -> Step:
    if tab:
        return _step("Open a second tab", UseSession(name="second", same_user_tab=True))
    return _step("A second visitor arrives", UseSession(name="second", role=w.role))


# ---------------------------------------------------------------- unusual paths
def unusual_paths(w: Workflow) -> Iterator[Idea]:
    name, start = w.label, w.open()
    calm = [no_5xx(S.HIGH), no_js_error()]
    if w.traceable and not w.changes_existing:
        yield idea("unusual_path", "back_after_submit", w, f"{name}: going back after saving does not save it twice",
                   "Going back and reloading may send the form again", "People use the back button to check what they typed",
                   [*start, *w.fill(), w.send(setup=True), *w.found(setup=True), _step("Go back", GoBack(), *calm), _step("Reload the page", Reload(), *calm),
                    *w.only_one()], impact=0.7, category=T.DATA_INTEGRITY)
        yield idea("unusual_path", "reload_after_submit", w, f"{name}: a reload right after saving does not save it twice",
                   "The reload may repeat the request that saved it", "An impatient reload is common on a slow page",
                   [*start, *w.fill(), w.send(setup=True), _step("Reload the page", Reload(), *calm), *w.found(setup=True), *w.only_one()],
                   impact=0.7, category=T.DATA_INTEGRITY)
        yield idea("unusual_path", "abandon_then_complete", w, f"{name}: an abandoned attempt does not disturb the next one",
                   "Something of the abandoned attempt may stay behind", "People leave a form halfway and return later",
                   [*start, *w.fill(), go(w.listed.url, *calm, title="Leave without saving"), go(w.page.url), *w.fill(), w.send(),
                    *w.found(), *w.only_one()], impact=0.6, category=T.WORKFLOW)
        yield idea("unusual_path", "two_visitors", w, f"{name}: two people who save at the same moment both keep their work",
                   "One visitor's work may replace or block the other's", "Two sessions are open on the same form",
                   [*start, *w.fill(), _second(w, tab=False), go(w.page.url), *w.fill("b"), w.send(),
                    _step("Return to the first visitor", UseSession(name="main")), w.send(), *w.found(),
                    *w.found("Look for the second visitor's record", suffix="b")],
                   impact=0.8, category=T.CONCURRENCY)
        offline = w.send(accept=False)
        offline.optional, offline.assertions, offline.title = True, [], "Submit without a connection"
        yield idea("unusual_path", "offline_then_retry", w, f"{name}: saving again after the connection was lost keeps one record",
                   "The failed attempt may leave a duplicate, or the form may no longer work", "Phones lose their connection all the time",
                   [*start, *w.fill(), _step("Lose the connection", Conditions(network="offline")), offline,
                    _step("Connect again", Conditions(network="normal")), go(w.page.url), *w.fill(), w.send(), *w.found(), *w.only_one()],
                   impact=0.6, category=T.RESILIENCE)
    yield idea("unusual_path", "repeat_workflow", w, f"{name}: doing it twice in a row works",
               "The second time may meet a state that the first one left behind", "Nothing resets the application between two uses",
               [*start, *w.fill(), w.send(setup=True), go(w.page.url), *w.fill("b"), w.send()], impact=0.5, category=T.WORKFLOW)
    yield idea("unusual_path", "reload_midway", w, f"{name}: a reload halfway does not break it",
               "After the reload the form may be in a state it does not expect", "A reload loses what the page keeps only in memory",
               [*start, *w.fill(), _step("Reload the half-filled page", Reload(), *calm), *w.fill(), w.send(), *w.found()],
               impact=0.5, category=T.WORKFLOW)
    if any(c.required for c in w.form.fields):
        yield idea("unusual_path", "error_first", w, f"{name}: it can be saved after a mistake was corrected",
                   "The form may keep the error, or lose its state after it was refused", "Most people first submit something incomplete",
                   _corrected(w, start), impact=0.6, category=T.WORKFLOW)
    yield idea("unusual_path", "second_tab", w, f"{name}: the same form in a second tab still works",
               "Sending the older tab may meet a token or state that is gone", "People open the same page twice",
               [*start, *w.fill(), _second(w, tab=True), go(w.page.url), *w.fill("b"), w.send(setup=True), _main(), w.send(accept=False)],
               impact=0.6, category=T.SESSION)
    out = sign_out_control(w) if w.role else None
    if out:
        protected = GUEST not in w.facts.reached[w.page.route]
        marker = w.facts.marker(w.page) if protected else None
        after = [go(w.page.url, check("element_absent", "The page is not shown after signing out", severity=S.HIGH, target=marker))] if marker else []
        yield idea("unusual_path", "signed_out_midway", w, f"{name}: sending the form after signing out elsewhere is refused cleanly",
                   "The open form may crash, or still act for the person who left", "Signing out in one tab leaves the other one open",
                   [*start, *w.fill(), _second(w, tab=True), go(w.page.url), click(out.target, "Sign out"), _main(),
                    w.send(accept=False), *after], impact=0.8, category=T.RELIABILITY)
    yield from _after_creation(w)


def _corrected(w: Workflow, start: list[Step]) -> list[Step]:
    empty = w.send(accept=False)
    empty.title = "Submit it empty"
    return [*start, empty, *w.fill(), w.send(), *w.found()]


def _after_creation(w: Workflow) -> Iterator[Idea]:
    """Actions on a record that the scenario made itself, so that nothing older is touched."""
    f = w.facts
    details = next((p for p in f.pages if area(p.route)[0] == w.area_key and p.route.rstrip("/").endswith("}")
                    and f.role_for(p) == w.role), None)
    if details is None or not w.traceable or w.changes_existing:
        return
    opened = _locate(f, w.listed, w.shown, w.value, "Open the new record", check("record_found", "The record can be found"), open=True, on_page=False)
    opened.setup = True
    made = [*w.open(), *w.fill(), w.send(setup=True), opened]
    for c, verb in _actions(details):
        title = spoken(c.name)
        where = f"{details.route}.{slug(c.name)}"
        if verb == "delete":
            yield idea("unusual_path", "use_after_delete", w, f"{w.label}: a page of something that was deleted fails cleanly",
                       "An open page may still act on the deleted record", "The back button leads to a record that is gone",
                       [*made, click(c.target, title, no_5xx()), _step("Go back", GoBack(), no_5xx()), _step("Reload the page", Reload(), no_5xx())],
                       impact=0.5, category=T.WORKFLOW, destructive=True, key=where)
            continue
        again = click(c.target, f"{title} again", no_5xx(S.HIGH), no_js_error(), optional=True)  # a button that is gone is the right answer
        yield idea("unusual_path", "action_twice", w, f"{title} twice on the same record does not break it",
                   f"“{title}” may take effect a second time", "The page still offers the action, or an older tab does",
                   [*made, click(c.target, title, no_5xx(S.HIGH), no_js_error()), _step("Reload the page", Reload(), no_5xx(S.HIGH)), again],
                   impact=0.9 if moves_money("POST", c.name) else 0.7, category=T.BUSINESS_LOGIC, destructive=c.destructive_hint, key=where)


def _actions(page: PageState) -> Iterator[tuple[ControlInfo, str]]:
    seen = set()
    for c in page.controls:
        offer = of_control(c, page.route) if c.kind == "button" and not c.disabled else None
        verb = offer.key.rsplit(".", 1)[-1].split("-")[0] if offer and offer.parent else ""
        if verb and verb not in _HARMLESS and verb not in seen and not sends_message("POST", c.name):
            seen.add(verb)
            yield c, verb


# ---------------------------------------------------------------- personas
def persona_variants(w: Workflow, personas: list[str]) -> Iterator[Idea]:
    P, name, who = Persona, w.label, {p: p.replace("_", " ") for p in personas}
    impact = 0.7 if w.traceable else 0.5

    def make(p: str, expect: str, doubt: str, why: str, steps: list[Step], **kw: Any) -> Idea:
        return idea("persona", f"persona_{p}", w, f"{name}: {expect}", doubt, why, steps, persona=p, **{"impact": impact} | kw)

    for p in personas:
        if p == P.FIRST_TIME:
            way = way_by_links(w.facts, w.page, w.role)
            if way:
                yield make(p, "a new visitor finds the way from the first page and completes it", "The way through links may be broken",
                           "Every other test opens the page by its address", [*way, *w.complete()], category=T.WORKFLOW)
        elif p == P.ERROR_PRONE:
            if any(c.required for c in w.form.fields):
                yield make(p, "it can be completed after several mistakes", "The form may not recover from an error",
                           "This person submits it empty, reloads, and only then fills it in",
                           [*_corrected(w, w.open())[:3], _step("Reload the page", Reload(), no_5xx()), *w.complete()])
        elif p == P.IMPATIENT:
            if w.traceable:
                yield make(p, "a triple click on the button saves one record", "Every click may save another record",
                           "This person does not wait for an answer",
                           [*w.open(), *w.fill(), w.send(accept=False, count=3), *w.found(setup=True), *w.only_one()], category=T.RELIABILITY)
        elif p == P.RESTRICTED:
            for role in other_roles(w)[:1]:
                if role not in w.facts.admins:
                    yield make(p, f"it also works for {role}", "It may only work with more permissions", "The page is open to this role",
                               [*w.open(role), *w.complete()], role=role)
        elif p == P.ADMINISTRATOR:
            for role in [r for r in other_roles(w) if r in w.facts.admins][:1]:
                yield make(p, f"it also works for {role}", "It may depend on data that only ordinary users have",
                           "The page is open to this role", [*w.open(role), *w.complete()], role=role)
        elif p == P.CONCURRENT:
            if w.traceable and not w.changes_existing:
                yield make(p, "a second person who starts at the same time does not get in the way", "Two open forms may share state",
                           "Both have the page open before either saves",
                           [*w.open(), _second(w, tab=False), go(w.page.url), *w.fill("b"), _main(), *w.fill(), w.send(), *w.found(),
                            _step("Return to the second visitor", UseSession(name="second")), w.send()], category=T.CONCURRENCY, impact=0.8)
        elif p == P.EXPERIENCED:
            field_ = next((c for c in reversed(w.form.fields) if is_text(c) and c.kind == "input" and not c.disabled), None)
            if field_:
                send = w.send()
                send.title, send.do = "Press Enter in the last text field", Press(key="Enter", target=field_.target)
                yield make(p, "the Enter key sends the form", "Only the button may work", "People who do this often do not reach for the mouse",
                           [*w.open(), *w.fill(), send, *w.found()], impact=0.4)
        else:  # mobile, low_bandwidth and keyboard: the worker changes the device, the connection or the way of input
            yield make(p, f"it works for a {who[p]} visitor", "It may depend on a large screen, a fast connection or a mouse",
                       "The same work in different conditions", [*w.open(), *w.complete()], impact=0.5, category=T.COMPATIBILITY)


# ---------------------------------------------------------------- invalid operations
def adversarial(facts: Facts, flows: list[Workflow]) -> Iterator[Idea]:
    for w in flows:
        numeric = {i: "999999999999" for i, c in enumerate(w.form.fields) if not c.disabled and (is_number(c) or is_text(c) and is_quantity(c))}
        if numeric:
            yield idea("adversarial", "extreme_values", w, f"{w.label}: impossibly large numbers are handled",
                       "A very large number may overflow or be accepted", "No limit protects a server that trusts the page",
                       [*w.open(), *fill_form(w.form, numeric), w.send(accept=False)], impact=0.6, category=T.BOUNDARY)
    base = facts.bundle.base_url.rstrip("/") + "/"
    asked: dict[str, set[str]] = {}
    for url in [p.url for p in facts.bundle.pages] + [urljoin(p.url, c.href) for p in facts.pages for c in p.controls if c.href]:
        parts = urlsplit(url)
        if parts.netloc == urlsplit(base).netloc and parts.query:
            asked.setdefault(parts.path, set()).update(parse_qs(parts.query, keep_blank_values=True))
    for p in facts.pages:
        if not facts.usable(p) or (p.status or 200) >= 400:
            continue
        if "{" in p.route:
            urls = [urljoin(base, re.sub(r"\{[^}]*\}", x, p.route).lstrip("/")) for x in ("0", "999999999", "not-a-number", "-1")]
            yield _addresses(facts, p, "odd_address", urls, "an id that does not exist is answered cleanly",
                             "An unknown id may crash the page", "Its address contains an id that anyone can change")
        names = sorted(asked.get(urlsplit(p.url).path, ()))[:4]
        if names:
            urls = [urljoin(base, urlsplit(p.url).path.lstrip("/")) + "?" + urlencode({n: x}) for n in names for x in ("-1", "x'")]
            yield _addresses(facts, p, "odd_query", urls, "unexpected parameters in the address are answered cleanly",
                             "A parameter may reach the database unchecked", f"The address takes {', '.join(names)}")
    done = set()
    for r in facts.bundle.requests:
        if (r.method != "POST" or "{" in r.route or r.route in done or r.resource_type not in ("xhr", "fetch") or not r.status or r.status >= 400
                or sends_message("POST", r.route) or moves_money("POST", r.route) or area(r.route)[0].startswith("auth.")):
            continue
        done.add(r.route)
        role = r.role if r.role in facts.roles else None
        fine = check("http_status", "The server refuses it without failing", "universal", S.HIGH, op="lt", number=500)
        headers = {"Content-Type": "application/json"}
        steps = [request("POST", r.url, title, fine, auth_role=role, **body) for title, body in (
            ("Send an empty object", {"json_body": {}}), ("Send a list", {"json_body": [1]}),
            ("Send broken JSON", {"raw_body": '{"a":', "headers": headers}))]
        key, expect = area(r.route)[0], f"POST {r.route} refuses malformed requests cleanly"
        yield Idea("adversarial", "malformed_request", f"api.POST {r.route}", expect, "A malformed body may crash the server",
                   "The page never sends one, so nobody may have tried", (key,), spec(
                       f"{PREFIX}malformed_request.POST {r.route}", expect, T.NEGATIVE, steps, adapter="api", feature_key=key, user_role=role,
                       mutates_state=True, risk=S.HIGH, objective=expect, hypothesis="A malformed body may crash the server",
                       technique="malformed_request"), 0.6)


def _addresses(facts: Facts, p: PageState, technique: str, urls: list[str], expect: str, doubt: str, why: str) -> Idea:
    key, role, text = area(p.route)[0], facts.role_for(p), f"{p.route}: {expect}"
    return Idea("adversarial", technique, f"page.{p.route}", text, doubt, why, (key,), spec(
        f"{PREFIX}{technique}.{p.route}", text, T.NEGATIVE, [login(role), *(go(u, no_5xx(S.HIGH)) for u in urls)], feature_key=key,
        user_role=role, risk=S.HIGH, objective=text, hypothesis=doubt, technique=technique), 0.5)


# ---------------------------------------------------------------- features that share data
def combinations(flows: list[Workflow]) -> Iterator[Idea]:
    for n, (a, b, shared, field_index) in enumerate(pairs(flows)):
        if n >= MAX_PAIRS:
            return
        both, key = (b.feature_key, b.area_key), f"{a.subject}+{b.subject}"
        if field_index is not None:
            option = b.form.fields[field_index]
            steps = [*a.open(), *a.fill(), a.send(setup=True), *a.found(setup=True), go(b.page.url),
                     *fill_form(b.form, skip={field_index}), fill_step(option, a.value), b.send(), *a.found("Look for the first record again")]
            yield idea("cross_feature", "use_new_record", a, f"What “{a.label}” makes can be used at once in “{b.label}”",
                       "A new record may be missing, stale or changed where another feature uses it", f"They share data: {shared}", steps,
                       impact=0.7, category=T.INTEGRATION, features=both, key=key)
        yield idea("cross_feature", "side_by_side", a, f"“{b.label}” in a second tab does not disturb “{a.label}”",
                   "One workflow may overwrite what the other keeps in the session", f"They share data: {shared}",
                   [*a.open(), *a.fill(), _second(a, tab=True), go(b.page.url), *b.fill(), b.send(setup=True), _main(), a.send(), *a.found()],
                   impact=0.6, category=T.INTEGRATION, features=both, key=key)


# ---------------------------------------------------------------- reactions to earlier rounds
def other_way_in(w: Workflow) -> Iterator[Idea]:
    """The workflow could not be reached by its address."""
    way = way_by_links(w.facts, w.page, w.role)
    if way:
        yield idea("unusual_path", "other_way_in", w, f"{w.label}: it can be reached and completed through links",
                   "The page may need a state that only its normal way sets up", "Opening its address directly did not work",
                   [*way, *w.complete()], category=T.WORKFLOW)
    for role in other_roles(w)[:1]:
        yield idea("unusual_path", "other_role_in", w, f"{w.label}: it can be completed as {role}", "Only this account may be affected",
                   f"It could not be reached as {w.role or 'a visitor who is signed out'}", [*w.open(role), *w.complete()], role=role)


def variations(facts: Facts, suspicious: ScenarioSpec, subject: str, feature_keys: tuple[str, ...]) -> Iterator[Idea]:
    """The same steps under other conditions, to see how far a failure reaches."""
    base = suspicious.key.removeprefix(PREFIX)
    if suspicious.technique.startswith("vary_") or suspicious.adapter != "browser":
        return
    flags = {"mutates_state": suspicious.mutates_state, "destructive": suspicious.destructive}

    def make(technique: str, what: str, steps: list[Step], role: str | None, persona: str | None) -> Idea:
        expect = f"{suspicious.title} ({what})"
        return Idea("unusual_path", technique, subject, expect, "The failure may reach further than the case that showed it",
                    f"“{suspicious.title}” failed in an earlier round", feature_keys, suspicious.model_copy(deep=True, update={
                        "key": f"{PREFIX}{technique}.{base}"[:300], "title": expect[:300], "steps": steps, "user_role": role,
                        "persona": persona, "technique": technique, "priority": 3, **flags,
                        "hypothesis": "The failure may reach further than the case that showed it"}), 0.7, persona)

    if suspicious.persona is None:
        yield make("vary_mobile", "on a phone", suspicious.steps, suspicious.user_role, Persona.MOBILE)
    first = next((s.do.url for s in suspicious.steps if s.do.action == "navigate"), "")
    page = next((p for p in facts.pages if p.url == first), None)
    # A scenario with several people keeps them: replacing one would test something else.
    if page and not any(isinstance(s.do, UseSession) for s in suspicious.steps):
        role = next((r for r in facts.roles if r in facts.reached[page.route] and r != suspicious.user_role), None)
        if role:
            steps = [login(role) if isinstance(s.do, Login) and s.do.role == suspicious.user_role else s for s in suspicious.steps]
            yield make("vary_role", f"as {role}", steps, role, suspicious.persona)


def all_ideas(facts: Facts, strategies: list[str], personas: list[str], flows: list[Workflow] | None = None) -> Iterator[Idea]:
    flows = main_workflows(facts) if flows is None else flows
    for w in flows:
        if "unusual_path" in strategies:
            yield from unusual_paths(w)
        if "persona" in strategies:
            yield from persona_variants(w, personas)
    if "adversarial" in strategies:
        yield from adversarial(facts, flows)
    if "cross_feature" in strategies:
        yield from combinations(flows)
