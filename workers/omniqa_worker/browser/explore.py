"""Exploration: autonomous, or steered by the run's mode (see ranking.py).

Every page state is reached by replaying a short path from a URL, so an action never depends on what happened to be on
screen. Candidate actions are ranked, each one runs once, and forms are submitted at most once per role.
"""

import hashlib
import heapq
import itertools
import re
import secrets
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml
from omniqa_contracts.discovery import (
    ControlInfo,
    DiscoveryBundle,
    FormInfo,
    Observation,
    ObservedRequest,
    PageState,
    Transition,
)
from omniqa_contracts.enums import Autonomy, EvidenceLevel, EvidenceType, Severity
from omniqa_contracts.protocol import Account, ApiAuth
from omniqa_contracts.scenario import Target
from playwright.sync_api import Error as PlaywrightError

from ..api_engine_graphql import find_graphql
from ..common import absolute, route_of
from ..errors import DeadlineExceeded, EnvironmentFailure, InfrastructureError, PolicyBlocked, TestDefect
from ..http_client import Auth, HttpClient, observed_api_auth
from ..runtime import JobContext
from .dom import INVENTORY
from .locate import find
from .login import dismiss_consent, login, storage_tokens
from .ranking import MODES, Candidate, Plan, factors
from .session import STATIC, BrowserSession, is_crash

LOGOUT = re.compile(r"log[\s_-]?(out|off)|sign[\s_-]?(out|off)|abmelden|cerrar sesi", re.I)
DESTRUCTIVE = re.compile(
    r"\b(delete|remove|destroy|erase|wipe|purge|reset|revoke|deactivate|disable|terminate|unsubscribe|suspend|ban|block|"
    r"cancel (?!$)|close account|empty|clear all|pay|purchase|buy|place order|check ?out now|transfer|refund|publish|deploy|"
    r"send|invite|approve|reject|archive)\b|🗑", re.I)
DESTRUCTIVE_URL = re.compile(r"/(delete|remove|destroy|purge|deactivate|revoke|cancel|approve|reject)(/|\?|$)", re.I)
FILE_LINK = re.compile(r"\.(pdf|zip|csv|xlsx?|docx?|png|jpe?g|gif|svg|mp4|gz|dmg|exe)$", re.I)
SAFE_WIDGET = {"aria-expanded", "aria-haspopup"}
# What the page already holds stays: another value could change the role or the email of the account that signs in.
ANSWERED = """e => e.type === 'radio'
  ? [...(e.form || document).querySelectorAll('input[type=radio]')].some(x => x.name === e.name && x.checked)
  : !!e.value && (!e.checkValidity || e.checkValidity())"""
OPENAPI_PATHS = ("/openapi.json", "/api/openapi.json", "/swagger.json", "/v3/api-docs", "/swagger/v1/swagger.json",
                 "/api/swagger.json", "/openapi.yaml", "/api/v1/openapi.json")


@dataclass
class Move:
    kind: str  # goto | click | submit
    url: str = ""
    target: Target | None = None
    form: str = ""
    label: str = ""
    why: dict[str, float] = field(default_factory=dict)  # ranking factors, shown in the timeline


@dataclass
class State:
    page: PageState
    path: list[Move]  # how to get back here
    shape: str  # what a visitor would call "the same screen"
    depth: int


def excluded(url: str, patterns: list[str]) -> bool:
    for p in patterns:
        try:
            if re.search(p, url):
                return True
        except re.error:
            if p in url:
                return True
    return False


def control_of(c: dict[str, Any]) -> ControlInfo:
    destructive = bool(DESTRUCTIVE.search(c["name"]) or (c["href"] and DESTRUCTIVE_URL.search(c["href"])))
    role = c["role"] if c["role"] and c["name"] else None
    return ControlInfo(
        kind=c["kind"], name=c["name"], href=c["href"], input_type=c["input_type"], field_name=c["field_name"],
        required=c["required"], disabled=c["disabled"], options=c["options"], attributes=c["attributes"],
        destructive_hint=destructive,
        target=Target(role=role, name=c["name"] if role else None, test_id=c["test_id"], label=c["label"] or None,
                      css=c["css"], description=f"{c['kind']} {c['name'] or c['field_name'] or c['css']}"[:200]))


def purpose_of(fields: list[ControlInfo], text: str) -> str:
    types = [f.input_type for f in fields]
    names = " ".join(f"{f.field_name or ''} {f.name}" for f in fields).lower()
    text = text.lower()
    passwords = types.count("password")
    if any(f.kind == "file" for f in fields):
        return "upload"
    if passwords:
        if passwords > 1 or re.search(r"regist|sign ?up|create (an )?account|join", text):
            return "reset" if re.search(r"reset|change password|new password", text) else "register"
        return "login"
    if re.search(r"forgot|reset|recover", text) and "email" in f"{types} {names}":
        return "reset"
    if "search" in types or re.search(r"\bsearch|\bquery\b|(^|\s)q(\s|$)|filter", f"{names} {text}"):
        return "search"
    if DESTRUCTIVE.search(text) and not [f for f in fields if f.input_type != "hidden"]:
        return "delete"
    if re.search(r"\b(edit|update|save changes)\b", text):
        return "edit"
    if fields:
        return "create"
    return "other"


def forms_of(raw: dict[str, Any], controls: list[ControlInfo], route: str) -> list[FormInfo]:
    out = []
    for f in raw["forms"]:
        members = [(c, r) for c, r in zip(controls, raw["controls"], strict=True) if r["form"] == f["index"]]
        fields = [c for c, _ in members if c.kind in ("input", "select", "textarea", "checkbox", "radio", "file")]
        submit = controls[f["submit"]] if f["submit"] is not None else next(
            (c for c, _ in members if c.kind == "button"), None)
        if not f["visible"] and not fields:
            continue
        out.append(_form(route, fields, submit, f["name"], f["method"], f["action"]))
    # Single-page apps often have fields without a <form>: group them with the next button after the last field.
    loose = [i for i, r in enumerate(raw["controls"]) if r["form"] == -1
             and controls[i].kind in ("input", "select", "textarea", "file")]
    if loose:
        submit = next((controls[i] for i in range(loose[-1] + 1, len(controls))
                       if controls[i].kind == "button" and raw["controls"][i]["form"] == -1), None)
        if submit:
            out.append(_form(route, [controls[i] for i in loose], submit, "", "script", ""))
    return out


def _form(route: str, fields: list[ControlInfo], submit: ControlInfo | None, name: str, method: str,
          action: str) -> FormInfo:
    text = f"{name} {submit.name if submit else ''} {route}"
    identity = "|".join(sorted({f.field_name or f.name for f in fields})) + f"|{submit.name if submit else ''}"
    if not fields:  # one-button forms, such as a delete button per row, differ only in their target
        identity += route_of(action)
    purpose = purpose_of(fields, text)
    key = f"{route}:{purpose}:{hashlib.sha256(identity.encode()).hexdigest()[:8]}"
    return FormInfo(key=key, name=name or (submit.name if submit else ""), purpose=purpose, method=method, action=action,
                    fields=fields, submit=submit)


def sample_value(f: ControlInfo, unique: str) -> str:
    """A value that ordinary validation accepts."""
    a = f.attributes
    text = f"{f.field_name or ''} {f.name} {a.get('placeholder', '')}".lower()
    kind = f.input_type or "text"
    if kind in ("number", "range") or (kind == "text" and re.search(r"\b(price|amount|quantity|qty|age|count)\b", text)):
        def number(name: str, default: float) -> float:
            try:
                return float(a.get(name, ""))
            except ValueError:
                return default

        low = number("min", 1)
        value = min(max(low, 5), number("max", max(low, 5)))
        return f"{value:g}"
    fixed = {"date": date.today().isoformat(), "datetime-local": f"{date.today().isoformat()}T10:00", "time": "10:00",
             "month": date.today().isoformat()[:7], "week": "{}-W{:02}".format(*date.today().isocalendar()[:2]),
             "color": "#336699", "url": "https://example.com/", "tel": "+15555550123"}
    if kind in fixed:
        return fixed[kind]
    if kind == "email" or "email" in text or "e-mail" in text:
        return f"qa+{unique}@example.com"
    if kind == "password":
        return f"Qa!{unique}9xZ"
    if "phone" in text:
        return "+15555550123"
    if re.search(r"\b(zip|postal)", text):
        return "10001"
    if kind == "search" or "search" in text or f.field_name == "q":
        return "a"
    value = f"QA {unique}"
    if re.search(r"user_?name|login|slug|handle", text):
        value = f"qa{unique}"
    longest, shortest = a.get("maxlength", ""), a.get("minlength", "")
    if shortest.isdigit():
        value = value.ljust(int(shortest), "x")
    return value[: int(longest)] if longest.isdigit() and int(longest) else value


def plan_of(data: Any) -> Plan:
    if data.mode not in MODES:
        raise TestDefect(f"Unknown exploration mode {data.mode!r}. Update this worker")
    routes = list(data.focus_routes)
    if data.mode in ("guided", "targeted"):
        routes += [route_of(absolute(data.base_url, u)) for u in data.focus_urls]
        if not data.focus_urls:
            raise TestDefect(f"{data.mode.capitalize()} exploration needs at least one address to start from")
    return Plan(data.mode, tuple(dict.fromkeys(routes)), data.priority_routes, frozenset(data.known_routes))


class Explorer:
    def __init__(self, ctx: JobContext, s: BrowserSession, bundle: DiscoveryBundle):
        self.ctx, self.s, self.bundle = ctx, s, bundle
        self.input = ctx.input
        p = ctx.policy
        # Production is explored like Observe mode: links and widgets, no submitted data.
        self.may_write = p.autonomy != Autonomy.OBSERVE and (not p.is_production or p.allow_destructive)
        self.pages: dict[str, PageState] = {}
        self.observations: dict[str, Observation] = {}
        self.requests: dict[tuple, ObservedRequest] = {}
        self.links_checked: set[str] = set()
        self.cov = bundle.coverage
        self.unique = secrets.token_hex(4)
        self.role = "guest"
        self.plan = plan_of(self.input)

    # ---- one role
    def explore(self, role: str | None, max_actions: int, deadline_left: float) -> None:
        """Stops at `max_actions`, or when only `deadline_left` seconds of the job remain."""
        self.role = role or "guest"
        s = self.s
        s.accept_dialogs = False  # a confirmation protects something: decline while exploring
        s.new_context()
        self._seen_requests, self._seen_exceptions = len(s.requests), len(s.exceptions)
        if role:
            account = self.ctx.account(role)
            try:
                if account is None:
                    raise EnvironmentFailure(f"No test account is stored for the role {role}")
                login(s, account)
                self.bundle.login_ok[role] = True
                self.bundle.api_auth = self.bundle.api_auth or self._api_auth(account)
            except EnvironmentFailure as e:
                self.bundle.login_ok[role] = False
                self.ctx.event("login.failed", str(e), role=role)
                return
        self.queue: list[tuple[float, int, str, Move]] = []
        self.order = itertools.count()
        self.states: dict[str, State] = {}
        self.planned: set[str] = set()
        self.submitted: set[str] = set()
        self.logins = 1
        self.families: dict[str, int] = {}
        starts = list(self.input.focus_urls)
        if self.plan.mode not in ("guided", "targeted"):
            starts = [*([self.s.page.url] if role else []), self.input.base_url, *starts]
        for url in starts:
            self._plan(Move("goto", absolute(self.input.base_url, url), label="start"), 1000, "")
        actions = 0
        stop = "nothing left to explore"
        while self.queue:
            self.ctx.check_cancelled()
            if actions >= max_actions:
                stop = "action budget reached"
                break
            if self.ctx.remaining_seconds() <= deadline_left:
                stop = "time budget reached"
                break
            if len(self.pages) >= self.ctx.policy.budget.max_states:
                stop = "state budget reached"
                break
            _, _, origin, move = heapq.heappop(self.queue)
            actions += 1
            self.cov.actions_taken += 1
            try:
                self._run(origin, move)
            except (TestDefect, PolicyBlocked) as e:
                self.ctx.event("explore.skipped", str(e), action=move.label)
            except EnvironmentFailure as e:
                if not self.states and role is None and not self.queue:
                    raise  # not even the start page works
                self.ctx.event("explore.skipped", str(e), action=move.label)
            except PlaywrightError as e:
                if is_crash(e):
                    raise InfrastructureError("The browser crashed") from None
                self.ctx.event("explore.skipped", str(e).splitlines()[0], action=move.label)
        self.cov.stop_reason = "; ".join(filter(None, [self.cov.stop_reason, f"{self.role}: {stop}"]))

    def _api_auth(self, account: Account) -> ApiAuth | None:
        """How the page itself signed in, if it used the application's API."""
        entries = []
        for x in self.s.requests[self._seen_requests :]:
            if x["method"] == "POST" and x["resource_type"] in ("xhr", "fetch"):
                r = x["response"]
                entries.append((x["method"], x["url"], r.request.post_data, x["status"],
                                self.s.response_body(x, 100_000), r.headers.get("set-cookie", "")))
        return observed_api_auth(entries, account)

    def _plan(self, move: Move, score: float, origin: str) -> None:
        ident = f"{move.kind}|{move.url.split('#')[0] if move.kind == 'goto' and '#/' not in move.url else move.url}|{move.form}"
        if move.kind == "click":
            ident += f"|{origin}|{move.target.css}"
        if ident in self.planned:
            return
        self.planned.add(ident)
        heapq.heappush(self.queue, (-score, next(self.order), origin, move))

    # ---- one action
    def _replay(self, path: list[Move]) -> None:
        for m in path:
            if m.kind == "goto":
                self.s.goto(m.url)
            else:
                find(self.s.page, m.target).click()
                self.s.settle()

    def _run(self, origin: str, move: Move) -> None:
        s, state = self.s, self.states.get(origin)
        self.ctx.event("step.planned", f"{move.kind} {move.label}", role=self.role, ranking=move.why)
        if move.kind == "goto":
            family = f"{route_of(move.url)}|{urlsplit(move.url).path.rsplit('/', 1)[0]}"
            s.goto(move.url)
            dismiss_consent(s)
            self.links_checked.add(move.url.split("#")[0])
            reached = self._observe([move], (state.depth + 1) if state else 0, from_url=True)
            self.families[family] = self.families.get(family, 0) + 1
            self._signals(move, state, reached)
        else:
            self._replay(state.path)
            before = s.mark()
            if move.kind == "submit":
                if not self._submit(state, move):
                    return
            else:
                find(s.page, move.target).click()
            reacted = s.changed_since(before)
            s.follow_popup()
            s.settle()
            if not self.s.in_scope(s.page.url):
                self.ctx.event("explore.left_scope", route_of(s.page.url))
                return
            self._mark_explored(state, move)
            failed = len(s.exceptions) > self._seen_exceptions  # reported as a JavaScript error instead
            if not reacted and not failed and move.kind == "click":
                self._dead_control(state, move)
            reached = self._observe([*state.path, move], state.depth + 1, from_url=False, source=state)
            self._signals(move, state, reached)
        if state is not None and reached.page.key != state.page.key:
            self.bundle.transitions.append(Transition(from_key=state.page.key, to_key=reached.page.key, role=self.role,
                                                      action=f"{move.kind} {move.label}"[:200], target=move.target))
        self._keep_role(state, move, reached)
        self.ctx.event("step.observed", f"{reached.page.route} ({reached.page.title})", role=self.role, url=s.page.url)

    def _keep_role(self, state: State | None, move: Move, reached: State) -> None:
        """Pages must be recorded under the role that really saw them."""
        if self.role == "guest":
            form = next((f for f in state.page.forms if f.key == move.form), None) if state and move.form else None
            if form and form.purpose == "register":  # many applications sign a new user in at once
                self.s.new_context()
        elif self.logins < 3 and any(f.purpose == "login" for f in reached.page.forms):
            self.logins += 1
            self.s.new_context()
            login(self.s, self.ctx.account(self.role))

    def _mark_explored(self, state: State, move: Move) -> None:
        for c in state.page.controls:
            if move.target is not None and c.target.css == move.target.css and not c.explored:
                c.explored = True
                self.cov.controls_explored += 1

    def _submit(self, state: State, move: Move) -> bool:
        form = next(f for f in state.page.forms if f.key == move.form)
        self.submitted.add(form.key)
        page = self.s.page
        chosen_radio: set[str] = set()
        for f in form.fields:
            if f.disabled:
                continue
            if f.kind == "file":
                kind = f.attributes.get("accept", "")
                name, mime = ("qa.csv", "text/csv") if "csv" in kind else ("qa.txt", "text/plain")
                find(page, f.target, hidden_ok=True).set_input_files(
                    {"name": name, "mimeType": mime, "buffer": b"OmniQA test file\n"})
                continue
            box = find(page, f.target, timeout=2, hidden_ok=f.kind in ("checkbox", "radio"))
            if f.kind == "select":
                if not box.evaluate(ANSWERED) and (value := next((o for o in f.options if o), None)):
                    box.select_option(value=value)
            elif f.kind == "checkbox":
                if f.required:
                    box.set_checked(True, force=True)
            elif f.kind == "radio":
                if f.field_name not in chosen_radio:
                    chosen_radio.add(f.field_name or "")
                    if not box.evaluate(ANSWERED):
                        box.set_checked(True, force=True)
            elif not box.evaluate(ANSWERED):
                box.fill(sample_value(f, self.unique))
        self.ctx.event("explore.submit", f"{form.purpose} form {form.name}", role=self.role)
        if form.submit:
            find(page, form.submit.target).click()
        elif form.fields:
            find(page, form.fields[-1].target).press("Enter")
        else:
            return False
        return True

    # ---- reading a state
    def _observe(self, path: list[Move], depth: int, from_url: bool, source: State | None = None) -> State:
        s = self.s
        raw = s.page.evaluate(INVENTORY)
        route = route_of(raw["url"])
        controls = [control_of(c) for c in raw["controls"]]
        forms = forms_of(raw, controls, route)
        moved = source is None or route_of(source.page.url) != route
        # The heading counts only within one address: on detail pages it is the name of the record.
        parts = [*sorted(f.key for f in forms if f.fields), *raw["dialogs"]]
        shape = "|".join([*parts, re.sub(r"\d+", "#", raw["heading"])])
        signature = hashlib.sha256(shape.encode()).hexdigest()[:8]
        key = route
        if source is not None and not moved:  # same address: a new state only if it looks different
            key = source.page.key if source.shape == shape else f"{route}#{signature}"
        elif raw["dialogs"]:
            key = f"{route}#{signature}"
        if moved or from_url or s.page.url != (source.page.url if source else ""):
            path = [Move("goto", raw["url"], label=route)] if self._addressable(raw, path) else path
        status = s.document.status if s.document and route_of(s.document.url) == route else None
        page = self.pages.get(key)
        if page is None:
            page = self.pages[key] = PageState(
                key=key, url=raw["url"], route=route, title=raw["title"], heading=raw["heading"], status=status,
                dialogs=raw["dialogs"], text_excerpt=raw["text"])
            page.screenshot_evidence_id = s.screenshot(f"{route} as {self.role}", role=self.role)
            self.cov.states_discovered += 1
            self.ctx.event("state.discovered", key, title=raw["title"], role=self.role)
        if self.role not in page.roles:
            page.roles.append(self.role)
        self._merge(page, controls, forms)
        for src in raw["broken_images"]:
            if s.in_scope(src):
                self._note("broken_image", f"broken_image:{route_of(src)}", f"Image does not load on {route}", src,
                           Severity.LOW, path)
        state = self.states.get(key)
        if state is None:
            state = self.states[key] = State(page, path, shape, depth)
            if depth < self.ctx.policy.budget.max_depth and self.plan.expands(route):
                self._candidates(state, controls, raw["controls"], forms)
        return state

    @staticmethod
    def _addressable(raw: dict[str, Any], path: list[Move]) -> bool:
        return not raw["dialogs"] or (len(path) == 1 and path[0].kind == "goto")

    def _merge(self, page: PageState, controls: list[ControlInfo], forms: list[FormInfo]) -> None:
        """Adds what another role or visit sees. Rows of a list count once, with two examples."""
        seen: dict[tuple, int] = {}
        for c in page.controls:
            k = (c.kind, c.name, c.field_name, route_of(c.href) if c.href else "")
            seen[k] = seen.get(k, 0) + 1
        fresh: dict[tuple, int] = {}
        for c in controls:
            k = (c.kind, c.name, c.field_name, route_of(c.href) if c.href else "")
            fresh[k] = fresh.get(k, 0) + 1
            if seen.get(k, 0) < min(fresh[k], 2) and len(page.controls) < 200:
                seen[k] = seen.get(k, 0) + 1
                page.controls.append(c)
                self.cov.controls_discovered += 1
        known = {f.key for f in page.forms}
        page.forms += [f for f in forms if f.key not in known]

    # ---- choosing
    def _candidates(self, state: State, controls: list[ControlInfo], raw: list[dict[str, Any]], forms: list[FormInfo]) -> None:
        in_form = {f.submit.target.css for f in forms if f.submit and f.fields}
        buttons: dict[str, int] = {}
        for c, r in zip(controls, raw, strict=True):
            if c.disabled or not r["reachable"]:
                continue
            script_link = c.kind == "link" and (not c.href or not c.href.startswith("http")
                                                or (r["raw_href"] or "").strip() in ("#", ""))
            if c.kind == "link" and not script_link:
                self._link(state, c, in_dialog=r["in_dialog"], in_nav=r["in_nav"])
            elif c.kind in ("button", "menu", "other") or script_link:
                if c.target.css in in_form or r["input_type"] == "reset":
                    continue
                if (c.href or "").startswith(("mailto:", "tel:")):
                    continue
                if LOGOUT.search(c.name):
                    continue
                if c.destructive_hint and not self.ctx.policy.allow_destructive:
                    self.cov.actions_skipped_by_policy += 1
                    continue
                harmless = c.kind == "menu" or bool(SAFE_WIDGET & c.attributes.keys())
                if not self.may_write and not harmless:
                    self.cov.actions_skipped_by_policy += 1
                    continue
                buttons[c.name] = buttons.get(c.name, 0) + 1
                if buttons[c.name] > 1:
                    continue  # the same button in every row
                self._rank(Move("click", target=c.target, label=c.name or c.target.css or ""), state, Candidate(
                    "click", state.page.route, c.name, state.depth, r["in_dialog"], r["in_nav"]))
        for f in forms:
            self._form(state, f)

    def _rank(self, move: Move, state: State, c: Candidate) -> None:
        move.why = factors(c, self.plan)
        self._plan(move, sum(move.why.values()), state.page.key)

    def _link(self, state: State, c: ControlInfo, **place: bool) -> None:
        url = c.href.split("#")[0] if "#/" not in c.href and "#!" not in c.href else c.href
        if not self.s.in_scope(url):
            p = urlsplit(url)
            self.s.external_origins.add(f"{p.scheme}://{p.netloc}")
            return
        if LOGOUT.search(f"{c.name} {urlsplit(url).path}") or excluded(url, self.input.exclude_patterns):
            return
        if c.destructive_hint and not self.ctx.policy.allow_destructive:
            self.cov.actions_skipped_by_policy += 1
            return
        if FILE_LINK.search(urlsplit(url).path) or "download" in c.attributes:
            return  # checked at the end, without opening it
        parts, route = urlsplit(url), route_of(url)
        if not self.plan.opens(route):
            return
        family = f"{route_of(url)}|{parts.path.rsplit('/', 1)[0]}"
        siblings = self.families.get(family, 0) + sum(
            1 for _, _, _, m in self.queue if m.kind == "goto" and m.url.rsplit("/", 1)[0] == url.rsplit("/", 1)[0])
        self._rank(Move("goto", url, label=c.name or parts.path), state, Candidate(
            "goto", route, c.name, state.depth, siblings=siblings, has_query=bool(parts.query),
            route_seen=any(st.page.route == route for st in self.states.values()), **place))

    def _form(self, state: State, f: FormInfo) -> None:
        if f.key in self.submitted or f.purpose == "login" or (self.role != "guest" and f.purpose in ("register", "reset")):
            return
        searches = f.purpose == "search" and f.method == "get"
        name = f"{f.name} {f.submit.name if f.submit else ''}"
        risky = f.purpose == "delete" or (f.submit is not None and f.submit.destructive_hint) or LOGOUT.search(name)
        if (not self.may_write and not searches) or (risky and not self.ctx.policy.allow_destructive):
            self.cov.actions_skipped_by_policy += 1
            return
        if LOGOUT.search(name) or excluded(f.action, self.input.exclude_patterns) or (not f.submit and not f.fields):
            return
        self._rank(Move("submit", target=f.submit.target if f.submit else None, form=f.key, label=f.name or f.purpose),
                   state, Candidate("submit", state.page.route, depth=state.depth,
                                    writes_records=f.purpose in ("create", "edit")))

    # ---- anomalies
    def _note(self, kind: str, key: str, title: str, detail: str, severity: Severity, path: list[Move],
              level: EvidenceLevel = EvidenceLevel.RUNTIME, target: Target | None = None, picture: bool = True,
              **data: Any) -> None:
        if key in self.observations:
            seen = self.observations[key].data.setdefault("roles", [])
            if self.role not in seen:
                seen.append(self.role)
            return
        shot = self.s.screenshot(title) if picture else None
        steps = ([f"Sign in as {self.role}"] if self.role != "guest" else []) + [
            f"Open {m.url}" if m.kind == "goto" else f"{'Fill in and submit' if m.kind == 'submit' else 'Click'} {m.label}"
            for m in path]
        self.observations[key] = Observation(
            key=key, kind=kind, title=title[:300], detail=detail[:2000], page_url=self.s.page.url, role=self.role,
            severity=severity, evidence_level=level, reproduction=steps, evidence_ids=[shot] if shot else [],
            target=target, data={**data, "roles": [self.role]})
        self.ctx.event("observation", title, kind=kind, severity=str(severity))

    def _signals(self, move: Move, state: State | None, reached: State) -> None:
        """Turns what the browser reported since the last action into observations."""
        s = self.s
        path = [move] if move.kind == "goto" else [*(state.path if state else []), move]
        fresh, self._seen_requests = s.requests[self._seen_requests :], len(s.requests)
        for x in fresh:
            if x["resource_type"] not in STATIC:
                k = (x["method"], x["route"], x["status"], self.role)
                self.requests.setdefault(k, ObservedRequest(
                    method=x["method"], url=x["url"], route=x["route"], status=x["status"], page_key=reached.page.key,
                    role=self.role, resource_type=x["resource_type"], request_content_type=x["request_content_type"],
                    response_content_type=x["response_content_type"], duration_ms=x["duration_ms"]))
            if x["status"] >= 500:
                self._note("server_error", f"server_error:{x['method']}:{x['route']}",
                           f"{x['method']} {x['route']} answers with status {x['status']}", s.response_body(x),
                           Severity.HIGH, path, method=x["method"], route=x["route"], status=x["status"])
            elif x["status"] in (404, 410) and x["resource_type"] in ("script", "stylesheet"):
                self._note("broken_asset", f"broken_asset:{x['route']}", f"{x['route']} is missing", x["url"],
                           Severity.MEDIUM, path, route=x["route"], status=x["status"])
            elif (x["status"] in (404, 410) and x["resource_type"] == "document" and move.kind == "goto"
                  and state is not None and x["url"].split("#")[0] == move.url.split("#")[0]):
                self._broken_link(state, move.url, move.label, x["status"], path)
        errors, self._seen_exceptions = s.exceptions[self._seen_exceptions :], len(s.exceptions)
        for e in errors:
            text = re.sub(r"\d+", "#", e["message"])
            self._note("js_exception", f"js_exception:{reached.page.route}:{hashlib.sha256(text.encode()).hexdigest()[:10]}",
                       f"JavaScript error on {reached.page.route}: {e['message']}", e["stack"] or e["message"],
                       Severity.INFO if e["blocked_scripts"] else Severity.MEDIUM, path,
                       message=e["message"], stack=e["stack"], caused_by_blocked_scripts=e["blocked_scripts"])

    def _broken_link(self, state: State, url: str, label: str, status: int, path: list[Move],
                     picture: bool = True) -> None:
        self._note("broken_link", f"broken_link:{route_of(url)}", f"Link {label!r} on {state.page.route} leads to status {status}",
                   url, Severity.MEDIUM, [*state.path, Move("click", label=label)] if state.path else path,
                   EvidenceLevel.DETERMINISTIC, picture=picture, route=route_of(url), status=status, linked_from=state.page.url)

    def _dead_control(self, state: State, move: Move) -> None:
        """Tried again on a fresh page, because a click before the scripts are ready is not a defect."""
        s = self.s
        self._replay(state.path)
        s.page.wait_for_timeout(800)
        before = s.mark()
        find(s.page, move.target).click()
        if s.changed_since(before, 3) or s.blocked_scripts:
            return
        self._note("dead_control", f"dead_control:{state.page.route}:{move.target.name or move.target.css}",
                   f"{move.label!r} on {state.page.route} does nothing",
                   "Two clicks, the second on a fresh page, changed nothing and sent no request.", Severity.MEDIUM,
                   [*state.path, move], target=move.target)

    def check_remaining_links(self) -> None:
        """Links that were not opened still get one GET each."""
        http = HttpClient(self.ctx, self.input.base_url)
        cookies = {c["name"]: c["value"] for c in self.s.context.cookies(self.input.base_url)}
        todo: dict[str, tuple[State, ControlInfo]] = {}
        for state in self.states.values():
            if not self.plan.expands(state.page.route):
                continue
            for c in state.page.controls:
                url = (c.href or "").split("#")[0]
                if (c.kind == "link" and url.startswith("http") and self.s.in_scope(url) and url not in self.links_checked
                        and not c.destructive_hint and not LOGOUT.search(f"{c.name} {url}")
                        and not excluded(url, self.input.exclude_patterns)):
                    todo.setdefault(url, (state, c))
        with http.client(cookies) as client:
            for url, (state, c) in list(todo.items())[:40]:
                self.ctx.check_cancelled()
                if self.ctx.remaining_seconds() < 20:
                    return
                self.links_checked.add(url)
                try:
                    status = http.fetch(client, "GET", url).status
                except (EnvironmentFailure, PolicyBlocked, TestDefect):
                    continue
                if status in (404, 410) or status >= 500:
                    self._broken_link(state, url, c.name, status, state.path, picture=False)


def session_auth(s: BrowserSession) -> Auth | None:
    """The identity that explored last: some servers show their schema only to signed-in users."""
    try:
        return Auth(storage_tokens(s), {c["name"]: c["value"] for c in s.context.cookies(s.base_url)})
    except PlaywrightError as e:
        if is_crash(e):
            raise InfrastructureError("The browser crashed") from None
        return None


def find_openapi(ctx: JobContext) -> tuple[dict[str, Any] | None, str | None]:
    http = HttpClient(ctx, ctx.input.base_url)
    paths = [ctx.input.openapi_url] if ctx.input.openapi_url else OPENAPI_PATHS
    with http.client() as c:
        for p in paths:
            try:
                r = http.fetch(c, "GET", absolute(urljoin(ctx.input.base_url, "/"), p))
            except (EnvironmentFailure, PolicyBlocked, TestDefect):
                continue
            if r.status != 200 or "<html" in r.body[:500].lower():
                continue
            try:
                doc = yaml.safe_load(r.body) if p.endswith((".yaml", ".yml")) else r.json
            except yaml.YAMLError:
                continue
            if isinstance(doc, dict) and isinstance(doc.get("paths"), dict) and ("openapi" in doc or "swagger" in doc):
                return doc, r.url
    return None, None


def discover(ctx: JobContext) -> dict:
    data = ctx.input
    bundle = DiscoveryBundle(base_url=data.base_url)
    bundle.openapi, bundle.openapi_url = find_openapi(ctx)
    roles: list[str | None] = [None, *data.roles]
    total = ctx.policy.budget.max_actions
    seconds = ctx.remaining_seconds()
    reserve = min(30, seconds * 0.15)
    with BrowserSession(ctx, data.base_url) as s:
        x = Explorer(ctx, s, bundle)
        try:
            for i, role in enumerate(roles):
                share = (total - bundle.coverage.actions_taken) // (len(roles) - i)
                x.explore(role, share, reserve + (seconds - reserve) * (len(roles) - i - 1) / len(roles))
                if x.role == "guest" or bundle.login_ok.get(x.role):
                    x.check_remaining_links()
            if ctx.remaining_seconds() > 15:
                bundle.graphql, bundle.graphql_url = find_graphql(ctx, list(x.requests.values()), session_auth(s))
        except DeadlineExceeded:
            bundle.coverage.stop_reason += "; job time limit reached"
        bundle.pages = list(x.pages.values())
        bundle.requests = list(x.requests.values())
        bundle.observations = list(x.observations.values())
        bundle.external_origins = sorted(s.external_origins)
        s.finish_recordings(None, keep_trace=False)
    return {"bundle_evidence_id": ctx.upload_json(EvidenceType.DISCOVERY_BUNDLE, bundle, "Discovery"),
            "coverage": bundle.coverage.model_dump()}
