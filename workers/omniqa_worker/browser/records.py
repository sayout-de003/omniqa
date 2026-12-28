"""Was a form accepted, and where is the record it saved?

A missing record is claimed only when the list was read to its end and demonstrably shows the field for other records.
In every other case the answer is that it cannot be told.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from omniqa_contracts.scenario import FindRecord
from playwright.sync_api import Error as PlaywrightError

from ..common import route_of
from ..errors import TestDefect
from .dom import COMMON
from .locate import find, matches
from .session import BrowserSession, is_crash

MAX_PAGES = 10

# Where the text is: in the page (outside messages that only echo it), in a field, and how many like entries hold it.
LOOK = "text => {" + COMMON + r"""
  const flat = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase(), want = flat(text);
  const echo = '[role=alert],[role=status],[aria-live],[class*=toast i],[class*=flash i],[class*=alert i],[class*=snackbar i],title,script,style,noscript,template';
  const holds = [...document.body.querySelectorAll('*')].filter(e => !e.closest(echo) && visible(e) && flat(e.innerText).includes(want));
  const leaves = holds.filter(e => ![...e.children].some(c => holds.includes(c)));
  // Copies are neighbours of the same kind whose text is the same apart from numbers. Cells of one row are not copies.
  const like = e => e.tagName + '|' + flat(e.innerText).replace(want, '*').replace(/\d+/g, '#');
  let count = leaves.length ? 1 : 0;
  for (const box of new Set(holds.map(e => e.parentElement))) {
    const groups = {};
    for (const c of box.children) if (holds.includes(c) && !/^(TD|TH|DT|DD)$/.test(c.tagName) && !/cell/.test(c.getAttribute('role') || '')) groups[like(c)] = (groups[like(c)] || 0) + 1;
    count = Math.max(count, ...Object.values(groups));
  }
  const field = [...document.querySelectorAll('input:not([type=hidden]):not([type=password]):not([type=search]),textarea')].find(e => visible(e) && flat(e.value).includes(want));
  return { page: leaves.length > 0, field: !!field, count, around: clean(leaves[0]?.innerText || field?.value) };
}"""

# The link that leads to the record: the text itself, or the first link of its row.
LINK = "text => {" + COMMON + r"""
  const flat = s => (s || '').replace(/\s+/g, ' ').trim().toLowerCase(), want = flat(text);
  const e = [...document.body.querySelectorAll('*')].filter(e => visible(e) && flat(e.innerText).includes(want)).pop();
  if (!e) return null;
  const own = e.closest('a[href]'); if (own) return own;
  const row = e.closest('tr,li,article,[role=row],[role=listitem]') || e.parentElement;
  return [...row.querySelectorAll('a[href]')].find(a => !/delete|remove/i.test(a.innerText + a.href)) || (e.closest('[onclick],[role=link],[role=button],button')); }"""

NEXT = "() => {" + COMMON + r"""
  const on = e => visible(e) && !e.disabled && e.getAttribute('aria-disabled') !== 'true' && !/\bdisabled\b/.test(e.className + ' ' + (e.parentElement?.className || ''));
  const all = [...document.querySelectorAll('a[href],button')].filter(on), name = e => clean(e.getAttribute('aria-label') || e.innerText || e.title);
  const more = all.find(e => e.rel === 'next' || /^(next( page)?|older|load more|show more|more results)\s*[›»→>]?$|^[›→]$/i.test(name(e)));
  if (more) return more;
  const now = [...document.querySelectorAll('[aria-current], .pagination .active, .page-item.active')].find(e => /^\d+$/.test(name(e)));
  const n = now ? parseInt(name(now)) : 1;
  return all.find(e => name(e) === String(n + 1) && /page/i.test((e.href || '') + (e.getAttribute('aria-label') || '') + (e.closest('[class*=pagina i],[aria-label*=pagina i]') ? 'page' : ''))) || null; }"""
LAST = "() => {" + COMMON + r"""
  const all = [...document.querySelectorAll('a[href],button')].filter(e => visible(e) && !e.disabled), name = e => clean(e.getAttribute('aria-label') || e.innerText || e.title);
  const last = all.find(e => e.rel === 'last' || /^last( page)?\s*[»→]?$|^»$/i.test(name(e)));
  if (last) return last;
  const pages = all.filter(e => /^\d+$/.test(name(e)) && (/[?&\/]page/i.test(e.href || '') || e.closest('[class*=pagina i],[aria-label*=pagina i]')));
  return pages.sort((a, b) => name(b) - name(a))[0] || null; }"""
NEWEST = "() => {" + COMMON + r"""
  const fresh = /newest|latest|most recent|recent(ly)? (added|created|first)|created.*(desc|↓)/i;
  for (const s of document.querySelectorAll('select')) { const o = [...s.options].find(o => fresh.test(o.text)); if (o && visible(s)) return { select: s.name || s.id, value: o.value }; }
  const link = [...document.querySelectorAll('a[href],button')].find(e => visible(e) && fresh.test(clean(e.innerText)));
  if (link) { window.__omniqa_sort = link; return { click: true }; }
  return null; }"""

# Column headers with a filled cell below them.
COLUMNS = "() => {" + COMMON + r"""
  const out = [];
  for (const t of document.querySelectorAll('table')) { if (!visible(t)) continue;
    const head = [...(t.tHead?.rows[0] || t.rows[0])?.cells || []], rows = [...t.rows].filter(r => r.querySelector('td'));
    head.forEach((h, i) => { if (rows.some(r => clean(r.cells[i]?.innerText).length > 1)) out.push(clean(h.innerText)); }); }
  for (const g of document.querySelectorAll('[role=grid],[role=table]')) if (g.tagName !== 'TABLE' && visible(g)) {
    const head = [...g.querySelectorAll('[role=columnheader]')], rows = [...g.querySelectorAll('[role=row]')].filter(r => r.querySelector('[role=cell],[role=gridcell]'));
    head.forEach((h, i) => { if (rows.some(r => clean(r.querySelectorAll('[role=cell],[role=gridcell]')[i]?.innerText).length > 1)) out.push(clean(h.innerText)); }); }
  return out; }"""

# The value of one field of the record that is open: in a form, or next to its label.
VALUE_OF = "([name, label]) => {" + COMMON + r"""
  const e = name && document.querySelector(`input[name="${CSS.escape(name)}"],textarea[name="${CSS.escape(name)}"]`);
  if (e && e.type !== 'hidden' && e.value) return clean(e.value);
  const flat = s => clean(s).replace(/[\s:*]+$/, '').toLowerCase();
  const l = label && [...document.querySelectorAll('dt,th')].find(x => flat(x.innerText) === flat(label));
  return l ? clean(l.nextElementSibling?.innerText) : ''; }"""

SUBMIT_STATE = "() => {" + COMMON + r"""
  const good = /\b(saved|created|added|updated|success\w*|submitted|received|sent|thank(s| you)|registered|welcome|done)\b/i;
  const bad = /\b(errors?|invalid|required|must|fail(ed)?|cannot|can't|could not|unable|not allowed|already (exists|taken|in use)|wrong|try again|please (enter|fill|select|choose|correct|provide))\b/i;
  const text = e => clean(e.innerText), boxes = css => [...document.querySelectorAll(css)].filter(e => visible(e) && text(e));
  const marked = [...document.querySelectorAll('[aria-invalid=true]')].filter(visible).map(e => e.labels?.[0]?.innerText || e.name || 'a field');
  const notes = boxes('[role=alert],[role=status],[aria-live],[class*=error i],[class*=invalid i],[class*=danger i],[class*=success i],[class*=toast i],[class*=flash i],[class*=alert i],[class*=message i],h1,h2').map(text).filter(t => t.length < 300);
  return { marked: marked.map(clean), bad: notes.filter(t => bad.test(t)), good: notes.filter(t => good.test(t) && !bad.test(t)) }; }"""
FORM_STATE = r"""e => { const f = e.form || e.closest('form'); if (!f) return { stopped: null, empty: false };
  const fields = [...f.elements].filter(x => /^(INPUT|TEXTAREA)$/.test(x.tagName) && !/^(hidden|submit|button|checkbox|radio|image|reset)$/.test(x.type));
  const wrong = f.noValidate ? null : [...f.elements].find(x => x.willValidate && !x.checkValidity());
  return { stopped: wrong ? (wrong.labels?.[0]?.innerText.trim() || wrong.name || 'a field') + ': ' + wrong.validationMessage : null,
    empty: fields.length > 0 && fields.every(x => x.value === x.defaultValue && !x.defaultValue) }; }"""


@dataclass
class Before:
    """What was known when the form was submitted."""

    url: str = ""
    requests: int = 0
    notes: frozenset[str] = frozenset()  # texts that were already there


@dataclass
class Found:
    text: str = ""
    where: str = ""  # page, field, list, search; "" = not found
    count: int = 0
    around: str = ""
    complete: bool = False  # the whole list was read
    shows_field: bool = False  # the list shows this field for other records
    seen_in_list: bool = False  # now, or in an earlier search of the same scenario
    label: str = "this field"
    notes: list[str] = field(default_factory=list)


def look(s: BrowserSession, text: str) -> dict[str, Any]:
    return s.page.evaluate(LOOK, text)


def _words(text: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", text).lower()))


def same_field(header: str, name: str, label: str) -> bool:
    """Exact words only: a similar header is no proof that the list shows the field."""
    return bool(_words(header)) and _words(header) in (_words(name), _words(label))


class RecordSearch:
    def __init__(self, s: BrowserSession, a: FindRecord, sent_from: str, earlier: Found | None):
        self.s, self.a, self.sent_from = s, a, sent_from
        self.out = Found(text=a.text, label=a.field_label or a.field_name or "this field",
                         seen_in_list=bool(earlier and earlier.seen_in_list))

    def _hit(self, where: str) -> bool:
        seen = look(self.s, self.a.text)
        if where == "page":
            # The form that was just sent still holds the text. That does not show that it was saved.
            place = "page" if seen["page"] else "field" if seen["field"] and self.s.page.url != self.sent_from else ""
        else:
            place = where if seen["page"] else ""
        if place:
            self.out.where, self.out.count, self.out.around = place, seen["count"], seen["around"]
            self.out.seen_in_list |= where in ("list", "search")
        return bool(place)

    def run(self) -> Found:
        s = self.s
        # The answer to a POST shows what was sent, not what was saved.
        if self.a.on_page and (s.document is None or s.document.method == "GET") and self._hit("page"):
            return self.out
        s.goto(self.a.list_url)
        if self._hit("list") or self._searched() or self._newest() or self._last() or self._walk():
            return self.out
        self.out.shows_field = self._shows_field()
        return self.out

    def _use(self, script: str) -> bool:
        control = self.s.page.evaluate_handle(script).as_element()
        if control is None:
            return False
        try:
            control.click(timeout=3000)
        except PlaywrightError as e:
            if is_crash(e):
                raise
            return False
        self.s.settle()
        return True

    def _searched(self) -> bool:
        if self.a.search is None or (box := matches(self.s.page, self.a.search)) is None:
            return False
        box.fill(self.a.text)
        box.press("Enter")
        self.s.settle()
        if self._hit("search"):
            return True
        self.s.goto(self.a.list_url)
        return False

    def _newest(self) -> bool:
        way = self.s.page.evaluate(NEWEST)
        if not way:
            return False
        if way.get("click"):
            self.s.page.evaluate("() => window.__omniqa_sort.click()")
        else:
            css = way["select"].replace("\\", "\\\\").replace('"', '\\"')
            self.s.page.locator(f'select[name="{css}"], select[id="{css}"]').first.select_option(value=way["value"])
        self.s.settle()
        return self._hit("list")

    def _last(self) -> bool:
        self.s.goto(self.a.list_url)
        return self._use(LAST) and self._hit("list")

    def _walk(self) -> bool:
        self.s.goto(self.a.list_url)
        for number in range(MAX_PAGES):
            self.s.ctx.check_cancelled()
            before = self.s.mark()
            self.s.page.evaluate("() => scrollTo(0, document.documentElement.scrollHeight)")  # lists that load on scrolling
            self.s.settle(2)
            if self._hit("list"):
                return True
            if not self._use(NEXT):
                height = self.s.fingerprint()
                self.s.page.evaluate("() => scrollTo(0, document.documentElement.scrollHeight)")
                self.s.settle(2)
                if self.s.fingerprint() == height:
                    self.out.complete = self.s.page.evaluate(LAST) is None or number > 0
                    return False
                continue
            if self._hit("list"):
                return True
            if self.s.fingerprint() == before[0]:
                return False
        return False

    def _shows_field(self) -> bool:
        s, a = self.s, self.a
        s.goto(a.list_url)
        if any(same_field(h, a.field_name, a.field_label) for h in s.page.evaluate(COLUMNS)):
            return True
        shown = s.page.evaluate("() => document.body.innerText.replace(/\\s+/g, ' ').toLowerCase()")
        links = s.page.evaluate("() => [...document.querySelectorAll('a[href]')].map(a => a.href)")
        here = route_of(s.page.url).split("#")[0].rstrip("/")
        records = [u for u in dict.fromkeys(links) if s.in_scope(u) and re.fullmatch(re.escape(here) + r"/\{id\}(/edit)?", route_of(u))]
        for url in records[:2]:  # does the list show what an existing record has in this field?
            s.goto(url)
            value = s.page.evaluate(VALUE_OF, [a.field_name, a.field_label])
            if len(value) >= 3 and value.lower() in shown:
                return True
        return False


def find_record(s: BrowserSession, a: FindRecord, sent_from: str, earlier: Found | None) -> Found:
    out = RecordSearch(s, a, sent_from, earlier).run()
    if a.open:
        if not out.where:
            return out  # record_found explains it
        if "{id}" not in route_of(s.page.url):
            link = s.page.evaluate_handle(LINK, a.text).as_element()
            if link is None:
                raise TestDefect("The list has no link that opens the record")
            link.click()
            s.settle()
    return out


Verdict = tuple[bool | None, str, str]


def record_found(r: Found) -> Verdict:
    want = "the saved record can be found"
    if r.where:
        return True, want, {"page": "shown after saving", "field": "shown in a form", "search": "found with the search"}.get(
            r.where, "shown in the list")
    if r.shows_field and r.complete:
        return False, want, f"not in the list, which shows {r.label} for other records"
    if not r.shows_field:
        return None, want, f"not seen, but nothing shows that the list displays {r.label}"
    return None, want, "not seen, but the list has more pages than could be read"


def record_absent(r: Found) -> Verdict:
    want = "the record is no longer there"
    if r.where:
        return False, want, "still shown in the list" if r.where != "search" else "still found with the search"
    if r.seen_in_list:
        return True, want, "not found"
    return None, want, "the list did not show the record before either"


def before_submit(s: BrowserSession) -> Before:
    state = s.page.evaluate(SUBMIT_STATE)
    return Before(s.page.url, len(s.requests), frozenset(state["bad"] + state["good"]))


def submitted(s: BrowserSession, target: Any, before: Before) -> Verdict:
    want, page = "the form is accepted", s.page
    # An answer that the test replaced or lost says nothing about whether the application accepted the form.
    writes = [x for x in s.requests[before.requests :] if x["method"] not in ("GET", "HEAD", "OPTIONS") and not x.get("injected")]
    state = page.evaluate(SUBMIT_STATE)
    bad = next((t for t in state["bad"] if t not in before.notes), None)
    good = next((t for t in state["good"] if t not in before.notes), None)
    refused = next((x for x in writes if x["status"] >= 400), None)
    if refused:
        return False, want, f"the server answered {refused['status']}" + (f": {bad}" if bad else "")
    control = matches(page, target)
    still = control is not None and route_of(page.url) == route_of(before.url)
    if state["marked"]:
        return False, want, f"these fields are marked as invalid: {', '.join(state['marked'][:5])}"
    form = control.evaluate(FORM_STATE) if still else {"stopped": None, "empty": False}
    if still and not writes and page.url == before.url and form["stopped"]:
        return False, want, f"the browser did not send it. {form['stopped']}"
    if bad and still:
        return False, want, f"the page says {bad!r}"
    if good:
        return True, want, f"the page says {good!r}"
    if bad:
        return False, want, f"the page says {bad!r}"
    if not still:
        return True, want, f"the form was left for {route_of(page.url)}"
    # A redirect back to the same page, or a data request that succeeded, is an acceptance too.
    if any(300 <= x["status"] < 400 or x["resource_type"] in ("xhr", "fetch") for x in writes) or (writes and form["empty"]):
        return True, want, "the server accepted it"
    return None, want, "the page does not show whether the form was accepted"


def open_field(s: BrowserSession, target: Any) -> str:
    return find(s.page, target, hidden_ok=True).input_value()
