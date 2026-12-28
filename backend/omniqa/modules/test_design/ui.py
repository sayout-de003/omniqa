"""What a tester tries in the browser: going back, a second tab, a lost answer, no connection, and going round the screen.
Everything works on a record that the scenario creates itself. Conventions, so every expectation is `heuristic`."""

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit

from omniqa_contracts.discovery import ControlInfo, FormInfo, PageState
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.naming import entity_name, field_name, resource
from omniqa_contracts.quality import LimitRule
from omniqa_contracts.scenario import (
    Conditions,
    Fault,
    FindRecord,
    GoBack,
    Reload,
    ScenarioSpec,
    Step,
    Target,
    UseSession,
    WaitFor,
)

from ..knowledge_graph.capabilities import of_form, single_object
from ..knowledge_graph.paths import area, normalize
from ..scenarios.build import (
    UNIQUE,
    check,
    click,
    fill_form,
    fill_step,
    fmt,
    go,
    is_number,
    is_text,
    login,
    no_5xx,
    no_js_error,
    number_attr,
    request,
    slug,
    spec,
    submit,
    valid_value,
)
from ..scenarios.generators import _LOGOUT, GUEST, Facts, _listing, _locate, _shown_text, start
from ..scenarios.violations import core
from .model import Api, Known, Maker, NotPossible, fields_of
from .rules import attempt

_ENGLISH = re.compile(r"\b(save|submit|create|add|name|title|email|password|search|new|sign in|log in|the|your|and)\b", re.I)
# A message that says something went wrong: by its role, by the usual class names, or by its words.
FAILURE = Target(css="[role=alert], [aria-invalid=true], .error, .alert, .toast, .notification, .snackbar, "
                     ":text-matches('error|fail|wrong|unable|could ?n.t|could not|can ?not|try again|offline|connection|timed? ?out|problem', 'i')",
                 description="a message that says it did not work")


def of_pages(f: Facts, api: Api, rules: list[Known]) -> Iterator[ScenarioSpec]:
    done = set()
    for p in f.pages:
        for form in p.forms:
            identity = (form.action, tuple(c.field_name or c.name for c in form.fields))
            if form.purpose != "create" or form.submit is None or not f.usable(p) or single_object(p.route) or identity in done:
                continue
            done.add(identity)
            shown, listed = _shown_text(form), _listing(f, p)
            if shown and listed:
                yield from _Form(f, p, form, shown[1], listed).scenarios()
            yield from _around_the_screen(f, p, form, api)
            yield from _rule_limits(f, p, form, rules)
    yield from _workflows(f)
    yield from _signed_out_elsewhere(f)
    yield from _api_to_screen(f, api)


def _request_of(f: Facts, p: PageState, form: FormInfo) -> str | None:
    """Path pattern of the request that this form sends without leaving the page. None for an ordinary form post: there the
    browser shows its own error page, and the application cannot say anything."""
    action = urlsplit(form.action).path
    sent = [r for r in f.bundle.requests if r.method in ("POST", "PUT") and r.resource_type in ("xhr", "fetch")]
    mine = next((r for r in sent if r.page_key == p.key), None) or next((r for r in sent if action and r.route == normalize(action)), None)
    if mine:
        return re.sub(r"\{[^}]*\}", "*", mine.route)
    return "/" if form.method == "get" and action in ("", urlsplit(p.url).path) else None


class _Form:
    """One form that creates a record which a list then shows."""

    def __init__(self, f: Facts, p: PageState, form: FormInfo, field: ControlInfo, listed: PageState):
        self.f, self.p, self.form, self.field, self.listed = f, p, form, field, listed
        self.value = valid_value(field)
        self.name = area(p.route)[1]
        offer = of_form(form, p.route)
        self.common = {"feature_key": offer.key if offer else area(p.route)[0], "user_role": f.role_for(p), "mutates_state": True}
        self.kept = check("field_value", "What was typed is still there", severity=S.MEDIUM, target=field.target, value=self.value)
        self.told = check("element_visible", "The page says that it did not work", severity=S.MEDIUM, target=FAILURE)

    def make(self, key: str, title: str, technique: str, hypothesis: str, steps: list[Step], category: T = T.RESILIENCE, **kw: Any) -> ScenarioSpec:
        kw = {"priority": 2, "risk": S.HIGH, **self.common, **kw}
        return spec(f"design.form.{self.p.route}.{self.form.key}.{key}", f"{self.name}: {title}", category, steps, technique=technique,
                    hypothesis=hypothesis, objective=hypothesis, **kw)

    def filled(self) -> list[Step]:
        return [*start(self.f, self.p), *fill_form(self.form)]

    def find(self, title: str, *checks: Any, **kw: Any) -> Step:
        return _locate(self.f, self.listed, self.field, self.value, title, *checks, **{"on_page": False, **kw})

    def once(self) -> Step:
        return self.find("Count the records", check("record_found", "The record was saved", severity=S.HIGH),
                         check("record_count", "It exists once", severity=S.HIGH, op="lte", number=1))

    def scenarios(self) -> Iterator[ScenarioSpec]:
        yield self.make("back_after_saving", "going back after saving creates no second record", "back_and_reload",
                        "The form may be sent again when the visitor goes back or reloads.",
                        [*self.filled(), submit(self.form, no_5xx()), Step(title="Reload the result", do=Reload(), assertions=[no_5xx()]),
                         Step(title="Go back", do=GoBack(), assertions=[no_5xx()], optional=True), self.once()], T.RELIABILITY)
        pattern = _request_of(self.f, self.p, self.form)
        words = " ".join([self.p.title, self.p.heading, self.p.text_excerpt, self.form.submit.name])
        if pattern and _ENGLISH.search(words):  # the words for a failure are known for this language only
            yield from self._failures(pattern)
        yield from self._stale_tab()

    def _failures(self, pattern: str) -> Iterator[ScenarioSpec]:
        def fault(answer: str) -> Step:
            return Step(title=f"The next save gets no proper answer ({answer.replace('_', ' ')})", do=Fault(url_pattern=pattern, method=None if pattern != "/" else "POST", answer=answer))

        again = submit(self.form)
        again = again.model_copy(update={"title": "Save again"})
        for answer, words in (("error_500", "the server fails"), ("timeout", "no answer comes"), ("malformed", "the answer is damaged")):
            # A request that hangs has to be given up first.
            failed = [submit(self.form, self.told, self.kept)] if answer != "timeout" else [
                submit(self.form), Step(title="Wait until the request is given up", do=WaitFor(milliseconds=22_000), assertions=[self.told, self.kept])]
            # A page that keeps what was typed lets the visitor try again. Then the record has to be there once.
            yield self.make(f"save_{answer}", f"the page helps when {words} while saving", "failure_while_saving",
                            "The page may stay silent, or lose what was typed.",
                            [*self.filled(), fault(answer), *failed, again, self.once()], priority=2 if answer == "error_500" else 3)
        yield self.make("save_lost_answer", "trying again after a lost answer creates one record", "retry_after_lost_answer",
                        "The first request was saved, although the page never heard of it.",
                        [*self.filled(), fault("after_send"), submit(self.form, self.told),
                         again.model_copy(update={"optional": True}), self.once()], T.RELIABILITY, priority=1)
        yield self.make("save_offline", "nothing is lost when the connection breaks while saving", "offline_while_saving",
                        "The page may lose what was typed, or say that it was saved.",
                        [*self.filled(), Step(title="The connection breaks", do=Conditions(network="offline")), submit(self.form, self.told, self.kept),
                         Step(title="The connection is back", do=Conditions(network="normal")), again, self.once()])

    def _stale_tab(self) -> Iterator[ScenarioSpec]:
        """Two visitors have the same record open in its edit form."""
        f, home = self.f, area(self.p.route)[0]
        edit = next(((x, e) for x in f.pages if area(x.route)[0] == home and "{" in x.route for e in x.forms if e.purpose == "edit" and e.submit
                     and f.role_for(x) == f.role_for(self.p)), None)
        if edit is None:
            return
        page, form = edit
        fields = [c for c in form.fields if is_text(c) and not c.disabled and c.input_type != "hidden" and UNIQUE in (valid_value(c) or "")]
        same = next((c for c in fields if c.field_name and c.field_name == self.field.field_name), None)
        other = next((c for c in fields if c is not same), None)
        details = next((x for x in f.pages if area(x.route)[0] == home and x.route.rstrip("/").endswith("}")), None)
        link = next((c for c in details.controls if re.search(r"\bedit\b", c.name, re.I)), None) if details else None
        if details is not page and link is None:
            return  # how a visitor gets to the form was not seen
        opened = [self.find("Open the record", check("record_found", "The record is in the list", severity=S.HIGH), open=True).model_copy(update={"setup": True}),
                  *([] if details is page else [click(link.target, "Open the edit page")])]
        first = [*self.filled(), submit(self.form, no_5xx()), *opened]
        second = Step(title="The same person opens a second tab", do=UseSession(name="second", same_user_tab=True))
        back = Step(title="Back to the first tab, which was not reloaded", do=UseSession(name="main"))
        if same and other:
            saved, late = f"{UNIQUE}n", valid_value(other)
            yield self.make("stale_tab", "saving an old tab does not undo a newer change", "stale_tab",
                            "The old tab may write back every field, also those that were changed in the meantime.",
                            [*first, second, *opened, fill_step(same, saved), submit(form, no_5xx()), back, fill_step(other, late), submit(form, no_5xx()),
                             Step(title="Look for the newer value", do=FindRecord(
                                 text=saved, list_url=self.listed.url, field_name=same.field_name or "", field_label=same.name, on_page=False), assertions=[
                                 check("record_found", "The change of the other tab is still there", severity=S.HIGH)])],
                            T.CONCURRENCY, priority=3, feature_key=f"{home}.edit")
        remove = next((c for c in page.controls if c.destructive_hint and re.search(r"delete|remove", c.name, re.I)), None)
        if same and remove:
            yield self.make("edit_deleted", "a record that someone deleted does not come back when an old tab saves it", "edit_after_delete",
                            "Saving may fail with an error page, or create the record again.",
                            [*first, second, *opened, click(remove.target, "Delete it in the second tab", no_5xx()), back,
                             submit(form, no_5xx(S.HIGH)), self.find("Look for the record", check("record_absent", "It stays deleted", severity=S.HIGH))],
                            T.CONCURRENCY, destructive=True, feature_key=f"{home}.edit")


# ---------------------------------------------------------------- screen and API together
def _around_the_screen(f: Facts, p: PageState, form: FormInfo, api: Api) -> Iterator[ScenarioSpec]:
    """Limits that the form shows, sent straight to the API. A browser check protects nobody."""
    r = api.find(resource(p.route))
    if r is None or "{" in r.create.path:
        return
    out: list[ScenarioSpec] = []
    for c in form.fields:
        name = r.in_body(r.create, c.field_name or "")
        declared = core(fields_of(r.create)[name])[0] if name else {}
        if not name or not is_number(c):
            continue
        low, high = number_attr(c, "min"), number_attr(c, "max")
        for limit, bad, known in ((low, (low or 0) - 1, "minimum"), (high, (high or 0) + 1, "maximum")):
            if limit is None or known in declared or f"exclusive{known.capitalize()}" in declared:
                continue  # the API description states it, so that is tested already

            def build(c=c, name=name, limit=limit, bad=bad, known=known) -> ScenarioSpec:
                m = Maker(api)
                fine = m.create(r)
                m.add(request("POST", r.create.url, f"Send {name} = {fmt(bad)} without the screen", no_5xx(), check(
                    "http_status", f"The API keeps to the {known} that the form shows", severity=S.HIGH, op="gte", number=400),
                    json_body=m.body(r.create, list(fine.parents), {name: int(bad) if bad == int(bad) else bad}), auth_role=fine.role))
                return m.build(f"{r.entity}.around_form.{field_name(name)}_{known}", f"The API also refuses {name} beyond the {known} of the form ({fmt(limit)})",
                               T.BUSINESS_LOGIC, r.create, "ui_and_api", "Only the form may check the value.")

            attempt(out, build)
    yield from out[:3]


def _api_to_screen(f: Facts, api: Api) -> Iterator[ScenarioSpec]:
    """A record that the API created appears in the list on the screen."""
    for r in list(api.resources.values()):
        page = next((p for p in f.pages if "{" not in p.route and resource(p.route) == r.entity and f.usable(p) and not p.route.endswith(("/new", "/create"))
                     and (p.status or 200) < 400), None)
        label = next((n for n, s in (r.body.get("properties") or {}).items() if re.search(r"(^|_)(name|title|subject|label)$", field_name(n))
                      and core(s)[0].get("type") == "string"), None)
        if page is None or label is None or "{" in r.create.path:
            continue

        def build(r=r, page=page, label=label) -> ScenarioSpec:
            m = Maker(api)
            role = f.role_for(page)
            if role is None:
                raise NotPossible("the page is public, so a delay may be intended")
            m.add(login(role))
            made = m.create(r, role=role)
            text = made.body.get(label)
            if not isinstance(text, str) or UNIQUE not in text:
                raise NotPossible("the record cannot be recognised")
            m.add(Step(title="Look for it on the screen", do=FindRecord(text=text, list_url=page.url, field_name=label), assertions=[
                check("record_found", "The list shows the record", severity=S.HIGH)]))
            built = m.build(f"{r.entity}.api_to_screen", f"A {r.entity.replace('_', ' ')} from the API appears on the screen", T.INTEGRATION, r.create,
                            "ui_and_api", "The screen and the API may read different data.")
            return built.model_copy(update={"adapter": "browser", "user_role": role})

        out: list[ScenarioSpec] = []
        attempt(out, build)
        yield from out


def _rule_limits(f: Facts, p: PageState, form: FormInfo, rules: list[Known]) -> Iterator[ScenarioSpec]:
    """The error may stand anywhere on the page, so a field that is not marked is only a hint."""
    for rule in rules:
        d = rule.definition
        if not isinstance(d, LimitRule) or d.of != "value" or resource(p.route) != entity_name(d.entity):
            continue
        i = next((i for i, c in enumerate(form.fields) if c.kind == "input" and field_name(c.field_name or "") == field_name(d.field)), None)
        if i is None:
            continue
        c = form.fields[i]
        for limit, attr, step in ((d.minimum, "min", -1), (d.maximum, "max", 1)):
            if limit is None or number_attr(c, attr) is not None:
                continue
            offer = of_form(form, p.route)
            yield spec(f"design.{rule.key}.form.{p.route}.{attr}", f"{c.name or c.field_name} refuses a value beyond {fmt(limit)}", T.BOUNDARY,
                       [*start(f, p), *fill_form(form, {i: fmt(limit + step)}), submit(form, no_5xx(), check(
                           "field_invalid", rule.statement or "The value is refused", severity=S.MEDIUM, target=c.target))],
                       feature_key=offer.key if offer else area(p.route)[0], user_role=f.role_for(p), mutates_state=True, priority=2, risk=S.MEDIUM,
                       technique="boundary", hypothesis=f"The form may not know the limit of {d.field}.", rule_keys=[rule.key], objective=rule.statement)


# ---------------------------------------------------------------- moving around
def _workflows(f: Facts) -> Iterator[ScenarioSpec]:
    """A step of a workflow that was seen while exploring survives a reload and going back."""
    pages = {p.key: p for p in f.bundle.pages}
    count = 0
    for t in f.bundle.transitions:
        a, b = pages.get(t.from_key), pages.get(t.to_key)
        if not a or not b or not t.target or a.route == b.route or not b.forms or not f.usable(a) or not f.usable(b) or count >= 6:
            continue
        marker = f.marker(b)
        role = None if t.role == GUEST else t.role
        if marker is None or any(x.purpose in ("login", "search") for x in b.forms) or (b.status or 200) >= 400:
            continue
        count += 1
        shown = check("element_visible", "The same step is still open", severity=S.MEDIUM, target=marker)
        yield spec(f"design.workflow.{a.route}.{b.route}", f"{b.title or b.route} survives a reload in the middle of the workflow", T.WORKFLOW,
                   [login(role), go(a.url), Step(title=t.action[:200] or "Go on", do=click(t.target, "").do), Step(
                       title="The next step is open", do=WaitFor(milliseconds=0), setup=True, assertions=[shown]),
                    Step(title="Reload", do=Reload(), assertions=[no_5xx(), no_js_error(), shown]),
                    Step(title="Go back", do=GoBack(), assertions=[no_5xx(), no_js_error()])],
                   feature_key=area(b.route)[0], user_role=role, priority=3, technique="back_and_reload", mutates_state=not t.target.role == "link",
                   hypothesis="The workflow may keep its state only in the open page.")


def _signed_out_elsewhere(f: Facts) -> Iterator[ScenarioSpec]:
    for role in f.roles[:2]:
        page = next((p for p in f.pages if role in f.reached[p.route] and GUEST not in f.reached[p.route] and "{" not in p.route and f.marker(p)), None)
        out = next((c for p in f.pages if role in f.reached[p.route] for c in p.controls if _LOGOUT.search(c.name)), None)
        if page is None or out is None:
            continue
        marker = f.marker(page)
        yield spec(f"design.session.{slug(role)}.two_tabs", f"Signing out in one tab also ends the other tab of {role}", T.SESSION,
                   [login(role), go(page.url, check("element_visible", "The page is open", target=marker)).model_copy(update={"setup": True}),
                    Step(title="Open a second tab", do=UseSession(name="second", same_user_tab=True)), go(page.url),
                    click(out.target, "Sign out there", no_5xx()), Step(title="Back to the first tab", do=UseSession(name="main")),
                    Step(title="Reload it", do=Reload(), assertions=[no_5xx(), check(
                        "element_absent", "The protected page is no longer shown", severity=S.HIGH, target=marker)])],
                   feature_key="auth.logout", user_role=role, priority=2, risk=S.HIGH, technique="session_change",
                   hypothesis="The other tab may go on with the old session.")
