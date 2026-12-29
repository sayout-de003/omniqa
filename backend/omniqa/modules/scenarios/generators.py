"""Deterministic scenario generation from what discovery saw. Pure functions: no database, no model.

Each assertion states its oracle. `universal` is wrong in any application, `specified` is stated by the API
description or the source, `heuristic` is a convention, so its failure alone never confirms a defect.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ControlInfo, DiscoveryBundle, FormInfo, Observation, PageState
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.outside import moves_money, sends_message
from omniqa_contracts.scenario import FindRecord, Reload, ScenarioSpec, Step, Target, Upload, WaitFor

from ..knowledge_graph.capabilities import of_control, of_form, single_object
from ..knowledge_graph.paths import area, is_admin, match, segments
from .build import (
    UNIQUE,
    accepted,
    changes_access,
    check,
    click,
    fill_form,
    fill_step,
    fmt,
    go,
    hint,
    is_email,
    is_number,
    is_quantity,
    is_text,
    login,
    no_5xx,
    no_js_error,
    number_attr,
    request,
    sample_file,
    slug,
    spec,
    submit,
    upload_step,
    valid_value,
)

GUEST = "guest"
_PERSONAL = re.compile(r"order|profile|account|invoice|message|setting|payment|address|notification|document|ticket", re.I)
_LOGOUT = re.compile(r"\b(log|sign)[ -]?(out|off)\b", re.I)


@dataclass
class SourceRoute:
    method: str
    path: str
    auth: list[str]


_GREETING = re.compile(r"(?i)(welcome|hello|hi|hey|good (morning|afternoon|evening)|hallo|willkommen|guten tag|bonjour|hola|namaste)\b.*\w")


@dataclass
class Facts:
    bundle: DiscoveryBundle
    source_routes: list[SourceRoute] = field(default_factory=list)

    def __post_init__(self):
        self.pages: list[PageState] = []
        seen = set()
        for p in self.bundle.pages:  # one representative state per route
            if p.route not in seen:
                seen.add(p.route)
                self.pages.append(p)
        self.reached: dict[str, set[str]] = {}
        for p in self.bundle.pages:
            self.reached.setdefault(p.route, set()).update(p.roles)
        self.roles = [r for r, ok in self.bundle.login_ok.items() if ok and r != GUEST]
        self.admins = {r for r in self.roles if re.search(r"admin|owner|super|manager|staff", r, re.I)}
        self.login_page = next((p for p in self.pages if any(f.purpose == "login" for f in p.forms)), None)

    def role_for(self, page: PageState) -> str | None:
        """The least privileged identity that reached the page. None = signed out."""
        reached = self.reached[page.route]
        if GUEST in reached:
            return None
        ordered = [r for r in self.roles if r not in self.admins] + [r for r in self.roles if r in self.admins]
        return next((r for r in ordered if r in reached), None)

    def usable(self, page: PageState) -> bool:
        return GUEST in self.reached[page.route] or self.role_for(page) is not None

    def marker(self, page: PageState) -> Target | None:
        """Something that shows only when this protected page itself is displayed."""
        def elsewhere(name: str) -> bool:
            return any(name.lower() in (o.heading + o.text_excerpt).lower() or any(name == c.name for c in o.controls)
                       for o in self.pages if o.route != page.route and GUEST in self.reached[o.route])

        states = [p for p in self.bundle.pages if p.route == page.route]
        # On a detail page the heading names the record, and a greeting names the person. Neither says which page this is.
        fixed = "{" not in page.route and len({p.heading for p in states}) == 1 and not _GREETING.match(page.heading)
        if page.heading and fixed and not elsewhere(page.heading):
            return Target(role="heading", name=page.heading, description=f"heading “{page.heading}”")
        for c in page.controls:
            if c.name and c.kind in ("button", "input", "select") and not _LOGOUT.search(c.name) and not elsewhere(c.name) and all(
                    any(c.name == x.name for x in p.controls) for p in states):  # every role sees it
                return c.target
        return None

    def list_page(self, page: PageState) -> PageState | None:
        """The page of the same area that most likely lists its records."""
        key = area(page.route)[0]
        options = [p for p in self.pages if area(p.route)[0] == key and "{" not in p.route
                   and is_admin(p.route) == is_admin(page.route) and not re.search(r"/(new|create|add|edit)\b", p.route)]
        return min(options, key=lambda p: len(segments(p.route)), default=None)


def start(facts: Facts, page: PageState) -> list:
    return [login(facts.role_for(page)), go(page.url)]


def base(facts: Facts, page: PageState, **kw) -> dict:
    return {"feature_key": area(page.route)[0], "user_role": facts.role_for(page), **kw}


# ---------------------------------------------------------------- pages
def page_scenarios(f: Facts) -> Iterator[ScenarioSpec]:
    for p in f.pages:
        if not f.usable(p) or (p.status or 200) >= 400:  # an error page is already an observation
            continue
        ok = check("http_status", "The page does not return an error status", "universal", S.HIGH, op="lt", number=400)
        yield spec(f"page.{p.route}.loads", f"{p.title or p.route} loads without errors", T.FUNCTIONAL,
                   [login(f.role_for(p)), go(p.url, ok, no_5xx(), no_js_error()),
                    click_reload(no_5xx(), no_js_error())],
                   **base(f, p, priority=2, risk=S.HIGH, objective="The page opens, and opens again after a refresh."))


def click_reload(*asserts):

    return Step(title="Reload the page", do=Reload(), assertions=list(asserts))


# ---------------------------------------------------------------- forms
def _shown_text(form: FormInfo) -> tuple[int, ControlInfo] | None:
    """The field whose value a list or detail page most likely shows: a name or title, else the first free text."""
    texts = [(i, c) for i, c in enumerate(form.fields)
             if is_text(c) and not c.disabled and UNIQUE in (valid_value(c) or "") and c.input_type != "hidden"]
    return next((x for x in texts if re.search(r"name|title|subject|label", hint(x[1]))), texts[0] if texts else None)


def form_scenarios(f: Facts) -> Iterator[ScenarioSpec]:
    done = set()
    for p in f.pages:
        for form in p.forms:
            identity = (form.purpose, form.method, form.action, tuple(c.field_name or c.name for c in form.fields))
            if form.submit is None or not f.usable(p) or identity in done or changes_access(form):
                continue
            done.add(identity)
            if form.purpose == "search":
                yield from _search(f, p, form)
            elif form.purpose == "login":
                yield from _login(f, p, form)
            elif form.purpose != "delete":
                yield from _data_form(f, p, form)


def _invalid_cases(form: FormInfo) -> Iterator[tuple[str, str, int, str, T, str, S]]:
    """(case, title, field index, bad value, category, oracle, severity)"""
    for i, c in enumerate(form.fields):
        if c.disabled or c.input_type == "hidden":
            continue
        name = c.name or c.field_name or f"field {i + 1}"
        if is_email(c):
            yield "invalid_email", f"{name} rejects an invalid email address", i, "not-an-email", T.NEGATIVE, "heuristic", S.MEDIUM
        numeric = is_number(c) or (is_text(c) and is_quantity(c))
        if numeric:
            lo, hi = number_attr(c, "min"), number_attr(c, "max")
            if lo is not None:
                yield "below_minimum", f"{name} rejects a value below {fmt(lo)}", i, fmt(lo - 1), T.BOUNDARY, "specified", S.MEDIUM
            elif is_quantity(c):
                yield "negative", f"{name} rejects a negative value", i, "-1", T.BOUNDARY, "heuristic", S.HIGH
            if hi is not None:
                yield "above_maximum", f"{name} rejects a value above {fmt(hi)}", i, fmt(hi + 1), T.BOUNDARY, "specified", S.MEDIUM
        if c.required and is_text(c) and not numeric:
            yield "blank", f"{name} rejects a value of only spaces", i, "   ", T.NEGATIVE, "heuristic", S.LOW
        if c.input_type == "password" and form.purpose == "register":
            first = next(j for j, x in enumerate(form.fields) if x.input_type == "password")
            if i == first:
                yield "weak_password", "Registration rejects a one-character password", i, "1", T.SECURITY, "heuristic", S.HIGH
            else:
                yield "password_mismatch", "Registration rejects passwords that differ", i, "Different-1!", T.NEGATIVE, "heuristic", S.MEDIUM


def _data_form(f: Facts, p: PageState, form: FormInfo) -> Iterator[ScenarioSpec]:
    prefix, label = f"form.{p.route}.{form.key}", form.name or f"{form.purpose} form"
    offer = of_form(form, p.route)
    feature = offer.key if offer else area(p.route)[0]
    common = {"feature_key": feature, "user_role": f.role_for(p), "mutates_state": True}
    # Saving over a record that already existed cannot be undone.
    single = single_object(p.route)
    existing = single or form.purpose == "edit" or "{" in p.route or re.search(r"setting|profile|account", p.route) is not None
    writes = {**common, "destructive": existing}
    begin = start(f, p)

    yield spec(f"{prefix}.valid", f"{label} accepts valid data", T.FUNCTIONAL,
               [*begin, *fill_form(form), submit(form, no_5xx(S.CRITICAL), no_js_error(),
                check("state_changed", "Submitting has a visible effect"), accepted(form))], priority=1, risk=S.HIGH, **writes)

    required = [c for c in form.fields if c.required and c.input_type != "hidden" and c.kind != "file"]
    main = required[0] if required else next((c for c in form.fields if is_text(c) or is_email(c)), None)
    if main and form.purpose in ("create", "register", "reset", "edit", "other"):
        clear = [fill_step(c, "") for c in form.fields if form.purpose == "edit" and c.kind in ("input", "textarea")
                 and c.input_type not in ("hidden", "checkbox", "radio") and not c.disabled]
        yield spec(f"{prefix}.empty", f"{label} asks for its required fields", T.NEGATIVE,
                   [*begin, *clear, submit(form, no_5xx(), check(
                       "field_invalid", f"{main.name or main.field_name} is marked as required",
                       "specified" if required else "heuristic", S.MEDIUM, target=main.target))],
                   priority=2, **writes)

    for case, title, i, bad, category, oracle, severity in _invalid_cases(form):
        c = form.fields[i]
        yield spec(f"{prefix}.{case}.{slug(c.field_name or c.name or str(i))}", title, category,
                   [*begin, *fill_form(form, {i: bad}), submit(form, no_5xx(), check(
                       "field_invalid", title, oracle, severity, target=c.target))],
                   priority=2 if severity == S.HIGH else 3, risk=severity, **writes)

    dates = [(i, c) for i, c in enumerate(form.fields) if c.input_type in ("date", "datetime-local")]
    first = next((x for x in dates if re.search(r"start|from|begin|check.?in", hint(x[1]))), None)
    last = next((x for x in dates if re.search(r"end|\bto\b|until|due|check.?out", hint(x[1]))), None)
    if first and last and first[0] != last[0]:
        late, early = ("2027-03-20", "2027-03-10") if last[1].input_type == "date" else ("2027-03-20T10:00", "2027-03-10T10:00")
        yield spec(f"{prefix}.reversed_dates", f"{label} rejects an end date before the start date", T.NEGATIVE,
                   [*begin, *fill_form(form, {first[0]: late, last[0]: early}), submit(form, no_5xx(), check(
                       "field_invalid", "The end date is marked as invalid", target=last[1].target))], **writes)

    shown = _shown_text(form)
    if shown:
        i, c = shown
        limit = int(number_attr(c, "maxlength") or 0)
        if not limit or limit > 40:
            odd = f"Zoë 東京 🚀 {UNIQUE}"
            yield spec(f"{prefix}.unicode", f"{label} keeps accents, other scripts and emoji", T.BOUNDARY,
                       [*begin, *fill_form(form, {i: odd}), submit(form, no_5xx(), accepted(form)),
                        *_kept(f, p, form, c, odd)], **writes)
            quoted = f"O'Brien \"100%\" \\ ; -- {UNIQUE}"
            yield spec(f"{prefix}.special_characters", f"{label} handles quotes and other special characters", T.NEGATIVE,
                       [*begin, *fill_form(form, {i: quoted}), submit(form, no_5xx(S.CRITICAL))], priority=2, risk=S.HIGH, **writes)
            markup = f'<b id="oq-{UNIQUE}">omniqa</b>'
            harmless = check("element_absent", "Markup typed by a user is shown as text, not rendered", "universal", S.HIGH,
                             target=Target(css=f"#oq-{UNIQUE}"))
            listed = f.list_page(p)
            yield spec(f"{prefix}.html_injection", f"{label} does not render HTML typed by a user", T.SECURITY,
                       [*begin, *fill_form(form, {i: markup}), submit(form, no_5xx(), harmless),
                        *([go(listed.url, harmless)] if listed and f.usable(listed) else [])], priority=1, risk=S.HIGH, **writes)
        if limit <= 0:
            yield spec(f"{prefix}.very_long_text", f"{label} handles very long text", T.BOUNDARY,
                       [*begin, *fill_form(form, {i: "L" * 5000}), submit(form, no_5xx())], **writes)

    if single and shown and form.purpose in ("create", "edit") and not re.search(r"user_?name|login|handle", hint(shown[1])):
        c = shown[1]
        yield spec(f"{prefix}.keeps_value", f"{label}: a saved value is still there after a reload", T.DATA_INTEGRITY,
                   [*begin, fill_step(c, valid_value(c)), submit(form, no_5xx(S.CRITICAL), accepted(form)),
                    *_kept(f, p, form, c, valid_value(c), S.HIGH)], priority=1, risk=S.HIGH, **writes)
    elif form.purpose == "create" and shown:
        yield from _record_scenarios(f, p, form, shown, prefix, common)
    if form.purpose == "register":
        email = next((c for c in form.fields if is_email(c)), None)
        if email:
            again = check("field_invalid", "The second registration with the same email is rejected", severity=S.HIGH, target=email.target)
            yield spec(f"{prefix}.duplicate_email", "Registration rejects an email that is already registered", T.NEGATIVE,
                       [*begin, *fill_form(form), submit(form, no_5xx()), login(None), go(p.url), *fill_form(form),
                        submit(form, no_5xx(), again)], priority=1, risk=S.HIGH, **common)
    for i, c in enumerate(form.fields):
        if c.kind == "file":
            yield from _upload(f, p, form, i, c, prefix, writes)


def _kept(f: Facts, p: PageState, form: FormInfo, c: ControlInfo, value: str, severity: S = S.MEDIUM) -> list[Step]:
    """Steps that read a saved value back unchanged: from the form itself, or from the record in its list."""
    if single_object(p.route) or form.purpose == "edit":
        return [go(p.url, check("field_value", f"{c.name or c.field_name} keeps the value", severity=severity, target=c.target, value=value))]
    listed = _listing(f, p)
    if listed is None or form.purpose != "create":
        return []
    return [_locate(f, listed, c, UNIQUE, "Look for the record", check(
        "record_shows", "The text is shown unchanged", severity=severity, value=value))]


def _locate(f: Facts, listed: PageState, c: ControlInfo, text: str, title: str, *asserts, **kw) -> Step:
    """Looks for a record in every place an application may show it."""
    search = next((x for form in listed.forms if form.purpose == "search" for x in form.fields
                   if x.kind == "input" and x.input_type != "hidden"), None)
    return Step(title=title, do=FindRecord(text=text, list_url=listed.url, field_name=c.field_name or "", field_label=c.name,
                                           search=search.target if search else None, **kw), assertions=list(asserts))


def _listing(f: Facts, p: PageState) -> PageState | None:
    listed = f.list_page(p)
    return listed if listed and f.usable(listed) and not single_object(listed.route) else None


def _record_scenarios(f: Facts, p: PageState, form: FormInfo, shown, prefix: str, common: dict) -> Iterator[ScenarioSpec]:
    """Life of a record the scenario creates itself, so nothing that already existed is touched."""
    i, c = shown
    value = valid_value(c)
    listed = _listing(f, p)
    if listed is None:
        return
    created = [*start(f, p), *fill_form(form), submit(form, no_5xx(S.CRITICAL), accepted(form))]
    label, home = area(p.route)[1], area(p.route)[0]
    present = check("record_found", "The new record can be found", severity=S.HIGH)
    yield spec(f"{prefix}.persists", f"{label}: a new record is saved and listed", T.DATA_INTEGRITY,
               [*created, _locate(f, listed, c, value, "Look for the new record", present),
                click_reload(check("record_shows", "The record is still there after a reload", severity=S.HIGH, value=value))],
               priority=1, risk=S.HIGH, **common)
    yield spec(f"{prefix}.double_submit", f"{label}: submitting twice creates one record", T.RELIABILITY,
               [*start(f, p), *fill_form(form), submit(form, no_5xx(), count=2),
                _locate(f, listed, c, value, "Count the new records", check(
                    "record_count", "Exactly one record exists", severity=S.HIGH, op="lte", number=1), on_page=False)],
               priority=1, risk=S.HIGH, **common)

    details = next((x for x in f.pages if area(x.route)[0] == home and x.route.rstrip("/").endswith("}")
                    and f.role_for(x) == f.role_for(p)), None)
    opened = _locate(f, listed, c, value, "Open the new record", present, open=True)
    remove = next(((x, ctl) for x in (listed, details) if x for ctl in x.controls
                   if ctl.destructive_hint and re.search(r"delete|remove", ctl.name, re.I)), None)
    if remove and details and remove[0] is details:
        # It has to be in the list first: only then does its absence mean anything.
        yield spec(f"{prefix}.delete", f"{label}: a deleted record is gone", T.FUNCTIONAL,
                   [*created, _locate(f, listed, c, value, "Open the new record", present, open=True, on_page=False),
                    click(remove[1].target, "Delete the record", no_5xx()),
                    _locate(f, listed, c, value, "Look for the deleted record", check(
                        "record_absent", "The deleted record is no longer listed", severity=S.HIGH), on_page=False)],
                   priority=1, risk=S.HIGH, **{**common, "feature_key": f"{home}.delete"}, destructive=True)
    edit = next(((x, e) for x in f.pages if area(x.route)[0] == home for e in x.forms
                 if e.purpose == "edit" and e.submit), None)
    field_ = next((x for x in edit[1].fields if x.field_name and x.field_name == c.field_name), None) if edit else None
    if edit and field_:
        page = edit[0]
        path = [opened] if details is page else [opened, click(Target(role="link", name="Edit"), "Open the edit page")]
        changed = f"{value} changed" if (number_attr(c, "maxlength") or 99) > 45 else f"{UNIQUE}x"
        yield spec(f"{prefix}.edit", f"{label}: an edit is saved", T.DATA_INTEGRITY,
                   [*created, *path, fill_step(field_, changed), submit(edit[1], no_5xx(), accepted(edit[1])),
                    _locate(f, listed, c, changed, "Look for the changed record", check(
                        "record_found", "The changed value is shown", severity=S.HIGH))],
                   priority=1, risk=S.HIGH, **{**common, "feature_key": f"{home}.edit"})
    search = next(((x, s) for x in (listed, *f.pages) for s in x.forms if s.purpose == "search" and s.submit
                   and area(x.route)[0] == home), None)
    box = next((x for x in search[1].fields if x.kind == "input" and x.input_type != "hidden"), None) if search else None
    if search and box:
        def find(q, *asserts):
            return [go(search[0].url), fill_step(box, q), submit(search[1], no_5xx(), *asserts)]

        searching = {**common, "feature_key": f"{home}.search"}
        # Whether the list shows this field has to be known before a search for it can fail.
        known = _locate(f, listed, c, value, "Look for the new record", present, on_page=False)
        yield spec(f"{prefix}.search_finds", f"{label}: search finds a record and leaves out others", T.FUNCTIONAL,
                   [*created, known, *find(value, check("text_visible", "The record is found", severity=S.HIGH, value=value)),
                    *find(f"nothing-{UNIQUE}", check("element_absent", "A record that does not match is not shown", severity=S.HIGH,
                                                    target=Target(role="link", name=value)))],
                   priority=1, risk=S.HIGH, **searching)
        if value.upper() != value:
            yield spec(f"{prefix}.search_case", f"{label}: search ignores upper and lower case", T.FUNCTIONAL,
                       [*created, known, *find(value.replace("Omniqa", "OMNIQA"), check(
                           "text_visible", "The record is found", severity=S.LOW, value=value))], priority=4, risk=S.LOW, **searching)


def _record_buttons(f: Facts, home: str, create_route: str) -> Iterator[tuple[PageState, ControlInfo, str, str]]:
    """(page, button, feature, role) for buttons that act on one record: "Ship order", "Archive". Every recorded state of the
    page counts, because another role may see other buttons."""
    done = set()
    for p in f.bundle.pages:
        if area(p.route)[0] != home or not p.route.rstrip("/").endswith("}") or (p.status or 200) >= 400:
            continue
        able = [r for r in p.roles if r in f.roles and r in f.reached[create_route]]
        role = next((r for r in able if r not in f.admins), able[0] if able else None)
        alone = [form.submit for form in p.forms if form.submit and all(c.input_type == "hidden" for c in form.fields)]
        for c in [*p.controls, *alone]:
            offer = of_control(c, p.route) if c.kind == "button" and not c.disabled else None
            if role is None or offer is None or not offer.key.startswith(f"{home}.") or offer.key in done:
                continue
            verb, address = offer.key.removeprefix(f"{home}."), "/" + slug(c.name)
            if verb in ("create", "edit", "delete", "search", "upload") or sends_message("POST", address) or moves_money("POST", address):
                continue
            done.add(offer.key)
            yield p, c, offer.key, role


def action_scenarios(f: Facts) -> Iterator[ScenarioSpec]:
    """Presses each such button on a record that the scenario created, so nothing that already existed is touched."""
    seen = set()
    for p in f.pages:
        home = area(p.route)[0]
        form = next((x for x in p.forms if x.purpose == "create" and x.submit), None)
        if form is None or home in seen or not f.usable(p):
            continue
        seen.add(home)
        shown, listed = _shown_text(form), _listing(f, p)
        for page, c, feature, role in _record_buttons(f, home, p.route):
            steps = [login(role), go(p.url), *fill_form(form), submit(form, no_5xx(S.CRITICAL), accepted(form))]
            if shown and listed:
                steps.append(_locate(f, listed, shown[1], valid_value(shown[1]), "Open the new record", check(
                    "record_found", "The new record can be found", severity=S.HIGH), open=True).model_copy(update={"setup": True}))
            # Without a name to look for, only an application that opens the new record itself can be tested here.
            steps.append(Step(title="The record is open", do=WaitFor(milliseconds=0), setup=True, assertions=[
                check("element_visible", f"{c.name} is offered", target=c.target)]))
            common = {"feature_key": feature, "user_role": role, "mutates_state": True, "destructive": c.destructive_hint}
            key, label = f"action.{page.route}.{slug(c.name)}", f"{c.name} on {page.route}"
            yield spec(f"{key}.works", f"{label} works on a new record", T.FUNCTIONAL,
                       [*steps, click(c.target, f"Use {c.name}", no_5xx(S.CRITICAL), no_js_error(), check(
                           "state_changed", "The page shows that something happened", severity=S.MEDIUM)),
                        click_reload(no_5xx(S.HIGH), no_js_error())], priority=1, risk=S.HIGH, **common)
            yield spec(f"{key}.twice", f"{label} survives a double click", T.RELIABILITY,
                       [*steps, click(c.target, f"Use {c.name} twice", no_5xx(S.HIGH), no_js_error(), count=2)], priority=3, risk=S.MEDIUM, **common)


def _upload(f: Facts, p: PageState, form: FormInfo, i: int, c: ControlInfo, prefix: str, common: dict) -> Iterator[ScenarioSpec]:

    begin = start(f, p)
    others = fill_form(form, skip={i})
    name = c.name or "file"

    def case(key, title, step, *asserts, **kw):
        return spec(f"{prefix}.{key}", title, kw.pop("category", T.NEGATIVE), [*begin, *others, step, submit(form, no_5xx(), *asserts)],
                    **common, **kw)

    if sample_file(c):
        yield case("upload_empty", f"{name} handles an empty file", upload_step(c, "omniqa-empty", content=""))
        yield case("upload_odd_name", f"{name} handles spaces, quotes and other scripts in a file name", upload_step(c, "omniqa 'ü 東京' (1)"))
    script = Step(title="Choose a script file", do=Upload(target=c.target, filename="omniqa.php", content="omniqa harmless text",
                                                          mime_type="application/x-php"))
    rejected = check("field_invalid", "A file type that is not allowed is rejected", "specified" if c.attributes.get("accept") else "heuristic",
                     S.HIGH, target=c.target)
    yield case("upload_wrong_type", f"{name} rejects a file type that is not allowed", script, rejected, category=T.SECURITY, risk=S.HIGH, priority=2)


def _search(f: Facts, p: PageState, form: FormInfo) -> Iterator[ScenarioSpec]:
    box = next((c for c in form.fields if c.kind == "input" and c.input_type != "hidden"), None)
    if box is None:
        return
    prefix, name = f"form.{p.route}.{form.key}", area(p.route)[1]
    steps = start(f, p)
    for q, title in (("", "an empty search"), (f"none-{UNIQUE}", "no results"), ("'", "a quote"), ("100%_\\", "wildcard characters"),
                     ("東京 🚀", "other scripts and emoji")):
        steps += [go(p.url), fill_step(box, q), submit(form, no_5xx(S.HIGH), no_js_error())]
        steps[-1].title = f"Search: {title}"
    offer = of_form(form, p.route)
    yield spec(f"{prefix}.search_robust", f"{name}: search handles unusual input", T.NEGATIVE, steps, **{
        **base(f, p, priority=2, risk=S.HIGH), "feature_key": offer.key if offer else area(p.route)[0]})


def _login(f: Facts, p: PageState, form: FormInfo) -> Iterator[ScenarioSpec]:
    secret = next((c for c in form.fields if c.input_type == "password"), None)
    user = next((c for c in form.fields if c is not secret and c.kind == "input" and c.input_type != "hidden"), None)
    if not secret or not user:
        return
    feature = {"feature_key": "auth.login"}
    yield spec("auth.login.empty", "Sign-in asks for a username and password", T.NEGATIVE,
               [login(None), go(p.url), submit(form, no_5xx(), check("field_invalid", "The username field is marked", target=user.target))], **feature)
    yield spec("auth.login.quote", "Sign-in handles a quote in the username", T.SECURITY,
               [login(None), go(p.url), fill_step(user, "o'brien"), fill_step(secret, "x' --"), submit(form, no_5xx(S.CRITICAL))],
               priority=1, risk=S.CRITICAL, **feature)
    for role in f.roles[:1]:
        protected = next((x for x in f.pages if GUEST not in f.reached[x.route] and role in f.reached[x.route] and f.marker(x)), None)
        if not protected:
            continue
        hidden = check("element_absent", "The protected page is not shown", severity=S.CRITICAL, target=f.marker(protected))
        yield spec("auth.login.wrong_password", "Sign-in rejects a wrong password", T.SECURITY,
                   [login(None), go(p.url), fill_step(user, "{{account.username}}"), fill_step(secret, f"wrong-{UNIQUE}"),
                    submit(form, no_5xx()), go(protected.url, hidden)], priority=1, risk=S.CRITICAL, user_role=role, **feature)


# ---------------------------------------------------------------- roles and sessions
def access_scenarios(f: Facts) -> Iterator[ScenarioSpec]:
    guarded = {s.path: s.auth for s in f.source_routes if s.auth and s.method in ("GET", "ANY")}

    def oracle(page: PageState, who: str) -> str:
        hit = match(page.route, guarded)
        guards = " ".join(guarded[hit[0]]) if hit and hit[1] else ""
        return "specified" if guards and (who == GUEST or re.search(r"admin|role|perm|staff", guards, re.I)) else "heuristic"

    protected = [p for p in f.pages if GUEST not in f.reached[p.route] and f.role_for(p)]
    protected.sort(key=lambda p: (not is_admin(p.route), len(p.route)))
    for p in protected[:25]:
        marker = f.marker(p)
        if marker is None:
            continue
        def denied(who, sev, *, page=p, target=marker):
            return go(page.url, check("element_absent", f"{page.route} is not shown to {who}", oracle(page, who), sev, target=target), no_5xx())

        yield spec(f"access.{p.route}.guest", f"{p.route} is not open to visitors who are signed out", T.AUTHORIZATION,
                   [login(None), denied(GUEST, S.HIGH)], feature_key=area(p.route)[0], priority=1, risk=S.HIGH)
        for role in f.roles:
            if role in f.reached[p.route] or role in f.admins:
                continue
            if is_admin(p.route) or f.reached[p.route] <= f.admins:
                yield spec(f"access.{p.route}.{slug(role)}", f"{role} cannot open {p.route}", T.AUTHORIZATION,
                           [login(role), denied(role, S.CRITICAL)], feature_key=area(p.route)[0], user_role=role, priority=1, risk=S.CRITICAL)
        # Another ordinary user's own record, by its address.
        if "{" in p.route and _PERSONAL.search(p.route):
            owner = f.role_for(p)
            for role in f.roles:
                if role != owner and role not in f.admins and role not in f.reached[p.route]:
                    yield spec(f"access.{p.route}.other.{slug(role)}", f"{role} cannot open a record that belongs to {owner}", T.AUTHORIZATION,
                               [login(role), denied(role, S.CRITICAL)], feature_key=area(p.route)[0], user_role=role, priority=1, risk=S.CRITICAL)

    for role in f.roles:
        mine = [p for p in protected if role in f.reached[p.route] and f.marker(p) and "{" not in p.route]
        if not mine:
            continue
        p = mine[-1]
        shown = check("element_visible", "The page is shown to its user", severity=S.CRITICAL, target=f.marker(p))
        yield spec(f"auth.session.{slug(role)}", f"{role} can sign in and stays signed in", T.SESSION,
                   [login(role), go(p.url, shown, no_5xx()), click_reload(shown)], feature_key="auth.login", user_role=role, priority=1, risk=S.CRITICAL)
        out = next((c for x in [p, *mine] for c in x.controls if _LOGOUT.search(c.name)), None)
        if out:
            yield spec(f"auth.logout.{slug(role)}", f"Signing out ends the session of {role}", T.SESSION,
                       [login(role), go(p.url), click(out.target, "Sign out", no_5xx()), go(p.url, check(
                           "element_absent", "The page is no longer shown", severity=S.HIGH, target=f.marker(p)))],
                       feature_key="auth.logout", user_role=role, priority=1, risk=S.HIGH)


# ---------------------------------------------------------------- files
def download_scenarios(f: Facts) -> Iterator[ScenarioSpec]:
    """Only links with the `download` attribute: they state that they offer a file."""
    done = set()
    for p in f.pages:
        for c in p.controls:
            offer = of_control(c, p.route)
            if c.kind != "link" or "download" not in c.attributes or not c.name or c.name in done or not f.usable(p):
                continue
            done.add(c.name)
            got = [check("file_downloaded", "A file arrives", "specified", S.HIGH),
                   check("file_downloaded", "The file is not empty", severity=S.MEDIUM, op="gt", number=0)]
            yield spec(f"download.{p.route}.{slug(c.name)}", f"{c.name} on {p.route} delivers a file", T.FUNCTIONAL,
                       [*start(f, p), click(c.target, f"Use {c.name}", no_5xx(), *got)],
                       **{**base(f, p, priority=2, risk=S.MEDIUM), "feature_key": offer.key if offer else area(p.route)[0]})


# ---------------------------------------------------------------- API calls seen in the browser, and guarded routes
def observed_api_scenarios(f: Facts) -> Iterator[ScenarioSpec]:
    open_to_guest = {(r.method, r.route) for r in f.bundle.requests if r.role == GUEST and r.status and r.status < 400}
    done = set()
    denied = {"one_of": [401, 403, 404]}
    for r in f.bundle.requests:
        k = (r.method, r.route)
        if (r.method != "GET" or r.resource_type not in ("xhr", "fetch") or r.role not in f.roles or k in open_to_guest or k in done
                or not r.status or r.status >= 400):
            continue
        done.add(k)
        yield spec(f"api.GET {r.route}.guest", f"GET {r.route} refuses a request without sign-in", T.AUTHORIZATION,
                   [request("GET", r.url, "Request it signed out", check(
                       "http_status", "Access is refused", severity=S.HIGH, **denied))],
                   adapter="api", feature_key=area(r.route)[0], priority=1, risk=S.HIGH)
        if r.role in f.admins:
            for other in [x for x in f.roles if x not in f.admins][:1]:
                yield spec(f"api.GET {r.route}.{slug(other)}", f"GET {r.route} refuses {other}", T.AUTHORIZATION,
                           [request("GET", r.url, f"Request it as {other}", check(
                               "http_status", "Access is refused", severity=S.CRITICAL, **denied), auth_role=other)],
                           adapter="api", feature_key=area(r.route)[0], user_role=other, priority=1, risk=S.CRITICAL)
    for s in f.source_routes:
        if s.method == "GET" and s.auth and segments(s.path)[:1] == ["api"] and not re.search(r"[{:<\[]", s.path) and ("GET", s.path) not in done:
            yield spec(f"api.GET {s.path}.guest", f"GET {s.path} refuses a request without sign-in", T.AUTHORIZATION,
                       [request("GET", s.path, "Request it signed out", check(
                           "http_status", f"The source guards this route with {', '.join(s.auth)}", "specified", S.HIGH, **denied))],
                       adapter="api", feature_key=area(s.path)[0], priority=1, risk=S.HIGH)


# ---------------------------------------------------------------- anomalies seen while exploring
def observation_scenario(o: Observation) -> ScenarioSpec | None:
    """Turns a one-time observation into a test that can be repeated."""
    role = None if o.role == GUEST else o.role
    url = str(o.data.get("url") or o.page_url)
    method = str(o.data.get("method") or "GET").upper()
    if not o.page_url and not url:
        return None
    steps = [login(role)]
    page_step = go(o.page_url or url)
    act = [click(o.target, f"Use {o.target.description or o.target.name or 'the control'}")] if o.target else []
    if o.kind in ("server_error", "broken_link") and method == "GET" and not act:
        steps.append(go(url, check("http_status", "The address does not return an error", "universal", o.severity, op="lt", number=400)))
    elif o.kind == "broken_link":
        steps.append(go(url, check("http_status", "The link target exists", "universal", o.severity, op="lt", number=400)))
    elif o.kind == "server_error" and act:
        act[0].assertions = [no_5xx(o.severity)]
        steps += [page_step, *act]
    elif o.kind == "js_exception":
        (act or [page_step])[-1].assertions = [check("no_console_error", "No uncaught JavaScript error", "universal", o.severity)]
        steps += [page_step, *act]
    elif o.kind == "dead_control" and act:
        act[0].assertions = [check("state_changed", "The control does something", severity=o.severity)]
        steps += [page_step, *act]
    else:
        return None
    # Replaying a click may repeat a write that exploration made.
    writes = bool(act) and o.kind == "server_error"
    place = o.page_url or url
    label = o.target.name or o.target.text or "" if o.target else ""
    offer = of_control(ControlInfo(kind="button", name=label, target=o.target), place) if o.target and label else None
    return spec(f"obs.{o.key}", o.title, T.REGRESSION, steps, feature_key=offer.key if offer else area(place)[0], user_role=role,
                priority=1, risk=o.severity, mutates_state=writes, objective="Repeat a problem that was seen during exploration.")


def generate(bundle: DiscoveryBundle, source_routes: list[SourceRoute] | None = None) -> list[ScenarioSpec]:
    from .graphql import graphql_scenarios
    from .openapi import openapi_scenarios

    facts = Facts(bundle, source_routes or [])
    out: dict[str, ScenarioSpec] = {}
    bodies = set()
    observed = (s for o in bundle.observations if (s := observation_scenario(o)))
    for group in (observed, access_scenarios(facts), form_scenarios(facts), action_scenarios(facts), page_scenarios(facts),
                  openapi_scenarios(facts), graphql_scenarios(facts), download_scenarios(facts), observed_api_scenarios(facts)):
        for s in group:
            body = (s.user_role, tuple(x.model_dump_json(exclude={"title"}) for x in s.steps))
            if s.key not in out and body not in bodies:
                bodies.add(body)
                out[s.key] = s
    return sorted(out.values(), key=lambda s: s.priority)
