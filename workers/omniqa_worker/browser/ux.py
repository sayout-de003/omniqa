"""Facts for the UX review: what a screen offers, and how it answers a few safe actions. It judges nothing.

Safe means: a form is only submitted while a required field is empty, a control with a destructive name is never let
through, and in Observe mode or on production nothing is clicked unless the browser itself is certain to stop the form.
"""

import re
from collections.abc import Callable
from typing import Any

from omniqa_contracts.enums import Autonomy, EvidenceType
from omniqa_contracts.outside import moves_money, sends_message
from omniqa_contracts.quality import UxCapture, UxInteraction, UxMessage
from playwright.sync_api import Error as PlaywrightError

from ..common import route_of
from ..errors import EnvironmentFailure, PolicyBlocked
from .dom import COMMON
from .explore import DESTRUCTIVE, LOGOUT
from .login import dismiss_consent
from .session import BrowserSession, is_crash

MAX_FORMS, MAX_CLICKS, MAX_DESTRUCTIVE = 3, 3, 2  # per page: enough to see the pattern, and it keeps an audit short
REMOVES = re.compile(r"\b(delete|remove|erase|destroy|wipe|purge)\b", re.I)

HELPERS = COMMON + r"""
  // Consent banners, chat widgets and captchas belong to somebody else.
  const FOREIGN = ['cookie', 'consent', 'gdpr', 'onetrust', 'usercentrics', 'intercom', 'crisp-c', 'drift-', 'hubspot-messages',
    'zendesk', 'tawk', 'recaptcha', 'hcaptcha', 'h-captcha', 'cf-turnstile'].map(w => `[id*="${w}" i],[class*="${w}" i]`).join(',');
  const foreign = e => { for (let f = e.closest(FOREIGN); f && f !== document.body && f !== document.documentElement; f = f.parentElement?.closest(FOREIGN))
      if (!f.querySelector('main,h1')) return true; return false; };
  // Really on the screen: nothing around it hides, folds or moves it away.
  const shown = e => { if (!visible(e)) return false;
    const r = e.getBoundingClientRect(); if (r.width < 2 || r.height < 2 || r.right + scrollX <= 0 || r.bottom + scrollY <= 0) return false;
    for (let x = e; x && x !== document.documentElement; x = x.parentElement) { const s = getComputedStyle(x);
      if (+s.opacity <= 0.05 || /inset\((50|100)%|rect\(0/.test(s.clipPath + s.clip)) return false;
      if (x !== e && x !== document.body && s.overflow !== 'visible') { const b = x.getBoundingClientRect(); if (b.width < 2 || b.height < 2) return false; } }
    return true; };
  const FIELD = 'input:not([type=hidden]):not([type=submit]):not([type=button]):not([type=reset]):not([type=image]),select,textarea';
  const ACTIVE = 'a[href],button,summary,input:not([type=hidden]),select,textarea,[role=button],[role=link],[role=menuitem],[role=tab],'
    + '[role=checkbox],[role=switch],[role=radio],[role=option],[role=combobox],[onclick],[contenteditable=true]';
  const words = (e, n = 300) => (e?.innerText || '').replace(/\s+/g, ' ').trim().slice(0, n);
  // Finds a field again after the page was loaded once more.
  const keyOf = e => [e.tagName, e.type || '', e.getAttribute('name') || e.id || e.getAttribute('aria-label') || e.getAttribute('placeholder') || ''].join('|');
  const beside = e => { let box = e.parentElement; // the one field that this text stands next to
    for (let i = 0; i < 3 && box && box !== document.body; i++, box = box.parentElement) { const f = box.querySelectorAll(FIELD);
      if (f.length === 1) return f[0]; if (f.length > 1) return null; } return null; };
  const texts = () => [...document.body.querySelectorAll('*')].filter(e => !/^(SCRIPT|STYLE|NOSCRIPT|OPTION|TEMPLATE)$/.test(e.tagName)
      && [...e.childNodes].some(n => n.nodeType === 3 && n.data.trim())).slice(0, 4000).filter(e => shown(e) && !foreign(e));
"""

CAPTURE = "() => {" + HELPERS + r"""
  const channel = c => { const s = c / 255; return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; };
  const light = c => 0.2126 * channel(c[0]) + 0.7152 * channel(c[1]) + 0.0722 * channel(c[2]);
  const rgba = v => { const m = /^rgba?\(([^)]+)\)$/.exec(v); if (!m) return null;
    const p = m[1].split(/[\s,\/]+/).filter(Boolean).map(parseFloat); return [p[0], p[1], p[2], p[3] ?? 1]; };
  const over = (a, b) => a.slice(0, 3).map((v, i) => v * a[3] + b[i] * (1 - a[3]));
  const hex = c => c ? '#' + c.slice(0, 3).map(v => Math.round(v).toString(16).padStart(2, '0')).join('') : '';
  // The colour behind an element. null when a picture or an unknown notation makes it a guess.
  const behind = e => { const stack = [];
    for (let x = e; x; x = x.parentElement) { const s = getComputedStyle(x), c = rgba(s.backgroundColor);
      if (s.backgroundImage !== 'none' || !c) return null; if (c[3] > 0) stack.push(c); if (c[3] === 1) break; }
    return stack.reverse().reduce((under, c) => over(c, under), [255, 255, 255]); };
  const labelOf = e => { const parts = [];
    for (const l of e.labels || []) if (shown(l)) { const c = l.cloneNode(true); c.querySelectorAll('select,textarea,input,button').forEach(x => x.remove()); parts.push(c.textContent); }
    for (const id of (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)) { const x = document.getElementById(id); if (x && shown(x)) parts.push(x.textContent); }
    if (clean(parts.join(' '))) return clean(parts.join(' '));
    const cell = e.closest('td,[role=gridcell]'); // a field in a table is named by its column
    if (cell && cell.cellIndex >= 0) { const th = cell.closest('table')?.querySelector('thead tr')?.children[cell.cellIndex]; if (words(th)) return words(th, 120); }
    let box = e.parentElement;
    for (let i = 0; i < 2 && box && box.tagName !== 'FORM' && box !== document.body; i++, box = box.parentElement) {
      if (box.querySelectorAll(FIELD).length !== 1) break;
      const c = [...box.querySelectorAll('*'), box].filter(x => !x.closest('button') && [...x.childNodes].some(n => n.nodeType === 3 && n.data.trim()) && shown(x));
      if (c.length) return words(c[0], 120); }
    const before = e.previousElementSibling; // text straight in front of the field
    return before && !before.matches(ACTIVE) && !before.querySelector(ACTIVE) && shown(before) ? words(before, 120) : ''; };
  const nameOf = e => { const by = (e.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean).map(i => document.getElementById(i)?.textContent || '').join(' ');
    return clean(by) || clean(e.getAttribute('aria-label')) || clean([...(e.labels || [])].map(l => l.innerText).join(' '))
      || (e.tagName === 'INPUT' && /^(submit|button|reset)$/.test(e.type) ? clean(e.value) || (e.type === 'button' ? '' : e.type) : '')
      || (e.matches(FIELD) ? '' : clean(e.innerText) || clean(e.alt) || clean([...e.querySelectorAll('img[alt]')].map(i => i.alt).join(' '))
        || clean(e.querySelector('svg title')?.textContent) || clean(e.querySelector('[aria-label]')?.getAttribute('aria-label'))) || clean(e.getAttribute('title')); };
  const REQUIRED = /\*|required|mandatory|erforderlich|pflicht|obligatoire|requis|obligatori|requerid/i, OPTIONAL = /optional|facultati|opcional/i;
  const markOf = (e, label) => { let t = label;
    for (const l of e.labels || []) t += getComputedStyle(l, '::after').content + getComputedStyle(l, '::before').content;
    const near = e.parentElement; if (near && near.querySelectorAll(FIELD).length === 1) t += words(near);
    t += e.getAttribute('placeholder') || '';
    if (OPTIONAL.test(t)) return 'optional'; if (REQUIRED.test(t)) return 'required';
    return e.form && e.required && /(all|every)[^.]{0,30}(required|mandatory)|required (fields|information)/i.test(words(e.form, 3000)) ? 'required' : ''; };
  const PLACE = [['dialog', DIALOG], ['navigation', 'nav,[role=navigation]'], ['search', '[role=search],search'], ['main', 'main,[role=main]'],
    ['complementary', 'aside,[role=complementary]'], ['banner', 'header,[role=banner]'], ['contentinfo', 'footer,[role=contentinfo]']];
  const placeOf = e => { let best = '', depth = -1; // the innermost landmark. A header inside the main part is not the page's header
    for (const [name, css] of PLACE) { const x = e.closest(css); if (!x) continue;
      if ((name === 'banner' || name === 'contentinfo') && x.parentElement?.closest('main,[role=main],article,section')) continue;
      let d = 0; for (let y = x; y; y = y.parentElement) d++; if (d > depth) { best = name; depth = d; } } return best; };
  const GROUP = 'dialog,[role=dialog],form,fieldset,article,li,tr,section,nav,header,footer,aside,[role=group],[role=toolbar],[role=tablist],[role=menu],[role=radiogroup],main';
  const groups = new Map(), groupOf = e => { const g = e.closest(GROUP); if (!g) return '';
    if (!groups.has(g)) groups.set(g, `${g.getAttribute('role') || g.tagName.toLowerCase()}-${groups.size + 1}`); return groups.get(g); };
  const forms = [...document.forms];
  const linesOf = e => { const r = document.createRange(); r.selectNodeContents(e); return new Set([...r.getClientRects()].filter(b => b.width > 1).map(b => Math.round(b.bottom / 4))).size; };
  const chosen = [], keep = window.__omniqa_ux = [], keys = [];
  const count = { active: 0, hidden: 0, text: 0, pointer: 0 }; let truncated = false;
  const readable = new Set(texts());
  for (const e of document.body.querySelectorAll('*')) {
    if (/^(SCRIPT|STYLE|NOSCRIPT|OPTION|TEMPLATE|BR)$/.test(e.tagName)) continue;
    let kind = '';
    if (e.matches(ACTIVE)) { if (e.parentElement?.closest('a[href],button')) continue; kind = shown(e) ? 'active' : 'hidden'; }
    else if (e.closest('a[href],button,summary,label,select')) continue;
    else { const s = getComputedStyle(e);
      if (s.cursor === 'pointer' && e.parentElement && getComputedStyle(e.parentElement).cursor !== 'pointer' && !e.querySelector(ACTIVE) && words(e, 80) && shown(e)) kind = 'pointer';
      else if (readable.has(e) && !e.closest('pre,code,samp,kbd,[contenteditable]') && !(e.parentElement?.closest('[role=button],[onclick]'))) kind = 'text'; }
    if (!kind || foreign(e)) continue;
    if (count[kind]++ >= ({ active: 250, hidden: 60, text: 250, pointer: 20 })[kind]) { truncated ||= kind !== 'hidden'; continue; }
    chosen.push([e, kind]);
  }
  const elements = chosen.map(([e, kind], i) => {
    keep.push(e); const s = getComputedStyle(e), field = e.matches(FIELD), active = kind === 'active' || kind === 'hidden';
    keys.push(field ? keyOf(e) : '');
    let r = e.getBoundingClientRect();
    // Pressing the label works as well, so it belongs to the target.
    if (/^(checkbox|radio)$/.test(e.type || '') && e.labels?.[0] && shown(e.labels[0])) { const l = e.labels[0].getBoundingClientRect(), x = Math.min(r.left, l.left), y = Math.min(r.top, l.top);
      r = { left: x, top: y, width: Math.max(r.right, l.right) - x, height: Math.max(r.bottom, l.bottom) - y }; }
    const under = e.parentElement ? behind(e.parentElement) : null, own = rgba(s.backgroundColor), at = behind(e), ink = rgba(s.color);
    const drawn = at && ink ? over(ink, at) : null, a = drawn && light(drawn), b = at && light(at);
    const label = field ? labelOf(e) : '';
    const described = (e.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean).map(x => document.getElementById(x)).filter(x => x && shown(x)).map(x => words(x)).join(' ');
    const block = kind === 'text' && words(e, 2000), lines = block && block.length >= 120 && !e.querySelector(ACTIVE + ',br,p,div,li') ? linesOf(e) : 0;
    let href = ''; if (e.tagName === 'A' && e.href) { try { const u = new URL(e.href); href = (u.origin === location.origin ? '' : u.origin) + u.pathname + (/^#!?\//.test(u.hash) ? u.hash : '') + (u.search ? '?' : ''); } catch {} }
    return { ref: 'e' + (i + 1), tag: e.tagName.toLowerCase(), role: e.getAttribute('role') || '', name: active || kind === 'pointer' ? nameOf(e) : '',
      text: field ? '' : words(e), box: [r.left + scrollX, r.top + scrollY, r.width, r.height].map(v => Math.round(v * 10) / 10),
      visible: kind !== 'hidden', interactive: active, disabled: !!e.disabled || e.getAttribute('aria-disabled') === 'true',
      style: { color: hex(drawn), background: own && own[3] > 0 && s.backgroundImage === 'none' ? hex(at) : '', surface: hex(under),
        image: s.backgroundImage !== 'none' ? 'yes' : '', font_size: String(parseFloat(s.fontSize)), font_weight: s.fontWeight, cursor: s.cursor,
        border: `${s.borderTopWidth} ${s.borderTopStyle}`, padding: s.padding, decoration: s.textDecorationLine },
      contrast: a === null || b === null ? null : Math.round((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) * 100) / 100,
      landmark: placeOf(e), form: e.form && forms.includes(e.form) ? 'f' + (forms.indexOf(e.form) + 1) : e.closest('form') ? 'f' + (forms.indexOf(e.closest('form')) + 1) : null,
      help_text: clean(described), placeholder: field ? clean(e.getAttribute('placeholder')) : '', label, input_type: e.tagName === 'INPUT' || e.tagName === 'BUTTON' ? e.type : '',
      autocomplete: e.getAttribute('autocomplete') || '', required: field && (!!e.required || e.getAttribute('aria-required') === 'true'),
      marked: field ? markOf(e, label) : '', filled: field && !/^(checkbox|radio)$/.test(e.type) && !!e.value, href,
      current: e.hasAttribute('aria-current') && e.getAttribute('aria-current') !== 'false' || e.getAttribute('aria-selected') === 'true'
        || /(^|[\s_-])(active|current|selected)([\s_-]|$)/i.test(`${e.className?.baseVal ?? e.className} ${e.parentElement?.className?.baseVal ?? e.parentElement?.className}`),
      inline: active && s.display === 'inline' && words(e.parentElement).length > words(e).length + 10, group: groupOf(e),
      line_chars: lines >= 3 ? Math.round(block.length / lines) : null };
  });
  // A table with a head and no rows is empty whatever the language. Other lists count only when the page says so.
  const EMPTY = /^(there (are|is) )?(no|nothing|0)\b.{0,60}\b(yet|found|available|here|to show|to display|results?|items?|records?|entries|data)\b|^(you have ?n.t|you have not|you don.t have|you have no)\b.{0,80}\b(yet|any|no)\b|\bis empty\b/i;
  let empty = false, says = '';
  for (const t of [...document.querySelectorAll('table,[role=grid],[role=table]')].filter(t => shown(t) && !foreign(t) && t.querySelector('th,[role=columnheader]'))) {
    const rows = [...t.querySelectorAll('tr,[role=row]')].filter(x => shown(x) && !x.querySelector('th[scope=col],[role=columnheader]') && !x.closest('thead,tfoot') && x.querySelector('td,[role=cell],[role=gridcell]'));
    const only = rows.length === 1 && rows[0].querySelectorAll('td,[role=cell],[role=gridcell]').length === 1 && t.querySelectorAll('th,[role=columnheader]').length > 1;
    if (!rows.length || only) { empty = true; says ||= only ? words(rows[0]) : ''; } }
  for (const e of readable) { const t = words(e); if (says || t.length > 160 || e.closest('nav,header,footer,form,' + ACTIVE)) continue; if (EMPTY.test(t)) { empty = true; says = t; } }
  const area = innerWidth * innerHeight, big = e => { const r = e.getBoundingClientRect(); return shown(e) && !foreign(e) && r.width * r.height > area / 10; };
  const opaque = [...document.querySelectorAll('iframe,canvas,object,embed')].some(big) || [...document.body.querySelectorAll('*')].some(e => e.shadowRoot && e.shadowRoot.querySelector(ACTIVE));
  return { keys, capture: { title: clean(document.title), elements, truncated, opaque, empty_state: empty, empty_text: says,
    headings: [...document.querySelectorAll('h1,h2,h3,h4,h5,h6')].filter(h => shown(h) && !foreign(h)).slice(0, 40).map(h => [+h.tagName[1], clean(h.innerText)]).filter(h => h[1]),
    text_excerpt: (document.body.innerText || '').replace(/\n{2,}/g, '\n').slice(0, 2000), scroll_height: document.documentElement.scrollHeight } };
}"""

# What can be read now, where the focus is and which fields are marked as wrong.
STATE = "() => {" + HELPERS + r"""
  const view = e => { const r = e.getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight && r.right > 0 && r.left < innerWidth; };
  const f = document.activeElement, fields = [...document.querySelectorAll(FIELD)];
  return { url: location.href, texts: texts().map(e => { const b = beside(e); return { text: words(e), key: b ? keyOf(b) : '', in_view: view(e) }; }),
    focus: f && f.matches(FIELD) ? keyOf(f) : '', invalid: fields.filter(e => e.getAttribute('aria-invalid') === 'true').map(keyOf),
    fields: fields.filter(shown).map(keyOf), dialogs: [...document.querySelectorAll(DIALOG)].filter(shown).length, native: window.__omniqa_native || 0,
    buttons: [...document.querySelectorAll('button,[role=button],input[type=submit]')].filter(shown).length }; }"""

# Forms that are sure to be refused: a visible required field is empty. `certain`: the browser itself will stop it.
FORMS = "() => {" + HELPERS + r"""
  const ux = window.__omniqa_ux || [], at = e => ux.indexOf(e);
  return [...document.forms].filter(f => shown(f) && !foreign(f)).map(f => {
    const all = [...f.elements].filter(e => e.matches && e.matches(FIELD) && shown(e) && !e.disabled && !e.readOnly);
    const must = all.filter(e => !/^(checkbox|radio|file|range|color)$/.test(e.type) && !e.value);
    const native = must.filter(e => e.required && e.willValidate), told = must.filter(e => e.getAttribute('aria-required') === 'true');
    const submit = [...f.elements].find(e => /^(submit|image)$/.test(e.type) && shown(e) && !e.disabled);
    return submit && { submit: at(submit), name: clean(submit.innerText || submit.value || submit.getAttribute('aria-label')) + ' ' + clean(f.getAttribute('aria-label') || f.id || ''),
      action: String(f.getAttribute('action') || ''), empty: native.length + told.length, certain: native.length > 0 && !f.noValidate && !submit.formNoValidate }; })
    .filter(f => f && f.submit >= 0 && f.empty); }"""

WATCH_NATIVE = r"""() => { window.__omniqa_native = 0;
  addEventListener('invalid', e => setTimeout(() => { if (!e.defaultPrevented) window.__omniqa_native++; }), true); }"""

# Everything that a click may change, styles and classes included, so that a reaction is never overlooked.
LOOK = """() => { let h = 0; const s = location.href + document.documentElement.outerHTML
  + [...document.querySelectorAll('input,select,textarea')].map(e => e.type === 'checkbox' || e.type === 'radio' ? e.checked : (e.value || '').length).join();
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0; return h; }"""


class UxAudit:
    def __init__(self, s: BrowserSession, role: str):
        self.s, self.ctx, self.role = s, s.ctx, role
        p = s.ctx.policy
        self.may_act = p.autonomy != Autonomy.OBSERVE and not p.is_production
        self.may_try_destructive = self.may_act and p.allow_destructive

    def run(self, url: str, route: str, act: bool) -> str:
        """Stores the capture of the page that is open now. With `act`, also what it does when it is used."""
        s, ctx = self.s, self.ctx
        view = f"{s.viewport[0]}x{s.viewport[1]}"
        raw = s.page.evaluate(CAPTURE)
        c = UxCapture(url=s.page.url, route=route, role=self.role, viewport=s.viewport, **raw["capture"])
        c.screenshot_evidence_id = s.screenshot(f"{route} at {view}", mask=ctx.input.mask_selectors, full_page=True, route=route, role=self.role)
        if act:
            self._interact(url, c, raw["keys"])
        return ctx.upload_json(EvidenceType.UX_CAPTURE, c, f"What {route} offers at {view}",
                               extra={"url": c.url, "route": route, "viewport": view, "role": self.role})

    # ---- actions
    def _interact(self, url: str, c: UxCapture, keys: list[str]) -> None:
        s, before = self.s, self.s.accept_dialogs
        s.accept_dialogs = False  # a question protects something
        try:
            for step in (self._forms, self._clicks, self._destructive):
                self.ctx.check_cancelled()
                step(url, c, keys)
        finally:
            s.accept_dialogs = before

    def _try(self, c: UxCapture, what: str, work: Callable[[], UxInteraction | None]) -> None:
        try:
            if found := work():
                c.interactions.append(found)
        except (EnvironmentFailure, PolicyBlocked) as e:
            c.not_checked.append(f"{what}: {e}"[:300])
        except PlaywrightError as e:
            if is_crash(e):
                raise
            c.not_checked.append(f"{what}: it could not be used ({str(e).splitlines()[0][:120]})")

    def _fresh(self, url: str) -> dict[str, Any]:
        self.s.goto(url)
        dismiss_consent(self.s)
        return self.s.page.evaluate(CAPTURE)

    def _press(self, i: int) -> None:
        self.s.page.evaluate_handle("i => window.__omniqa_ux[i]", i).as_element().click(timeout=3000)

    def _forms(self, url: str, c: UxCapture, keys: list[str]) -> None:
        forms = self.s.page.evaluate(FORMS)
        left_out = 0
        done = 0
        for f in forms:
            # Without the browser's own check, a server that is less strict than the page could take the form.
            reaches_out = sends_message("POST", f["action"]) or moves_money("POST", f["action"])
            safe = f["certain"] or (self.may_act and not reaches_out)
            if DESTRUCTIVE.search(f["name"]) or LOGOUT.search(f["name"]) or not safe or done == MAX_FORMS:
                left_out += 1
                continue
            done += 1
            i = f["submit"]
            self._try(c, f"The form of {c.elements[i].name!r}", lambda i=i, first=done == 1: self._empty_submit(url, c, keys, i, first))
        if left_out:
            c.not_checked.append(f"{left_out} form(s) were not submitted empty, because that could change something here or the limit was reached")

    def _empty_submit(self, url: str, c: UxCapture, keys: list[str], i: int, first: bool) -> UxInteraction | None:
        s, page = self.s, self.s.page
        if not first and not self._same(self._fresh(url), c, i):
            return None
        page.evaluate(WATCH_NATIVE)
        before, sent, shown_dialogs, activity = page.evaluate(STATE), len(s.requests), len(s.dialogs), s.activity
        blocked: list[str] = []

        def stop_writes(route) -> None:
            if route.request.method in ("GET", "HEAD", "OPTIONS"):
                route.fallback()
            else:
                blocked.append(route.request.method)
                route.abort("blockedbyclient")

        if not self.may_act:
            page.route("**/*", stop_writes)
        try:
            self._press(i)
            page.wait_for_timeout(400)
            s.settle(4)
            after = page.evaluate(STATE)
            shot = s.screenshot(f"{c.route} after sending the empty form", mask=self.ctx.input.mask_selectors, role=self.role)
        finally:
            if not self.may_act:
                page.unroute("**/*", stop_writes)
        refs = {k: e.ref for k, e in reversed(list(zip(keys, c.elements, strict=True))) if k}
        old = {t["text"] for t in before["texts"]}
        messages = [UxMessage(text=t["text"], ref=refs.get(t["key"]), in_view=t["in_view"]) for t in after["texts"] if t["text"] not in old][:12]
        messages += [UxMessage(text=d) for d in s.dialogs[shown_dialogs:]]
        invalid = [refs[k] for k in after["invalid"] if k in refs]
        writes = [r for r in s.requests[sent:] if r["method"] not in ("GET", "HEAD", "OPTIONS")]
        refused = next((r["status"] for r in reversed(writes) if r["status"] >= 400), None)
        form_keys = {k for k, e in zip(keys, c.elements, strict=True) if k and e.form == c.elements[i].form}
        if after["native"]:
            outcome = "native"
        elif not form_keys & set(after["fields"]):
            outcome = "accepted"  # the form is gone, so it was taken or led elsewhere
        elif messages or invalid:
            outcome = "messages" if refused or invalid or not writes or any(m.ref for m in messages) or self._looks_wrong(messages) else "unknown"
        elif blocked or self.s.blocked_scripts:
            outcome = "unknown"
        else:
            outcome = "silent" if refused or s.activity == activity else "unknown"
        return UxInteraction(kind="empty_submit", ref=c.elements[i].ref, outcome=outcome, messages=messages, invalid_refs=invalid,
                             focus_ref=refs.get(after["focus"]), status=refused, screenshot_evidence_id=shot)

    @staticmethod
    def _looks_wrong(messages: list[UxMessage]) -> bool:
        return any(re.search(r"error|invalid|required|must|please|wrong|fail|missing", m.text, re.I) for m in messages)

    @staticmethod
    def _same(raw: dict[str, Any], c: UxCapture, i: int) -> bool:
        """The page may differ on the next visit. Then nothing is pressed."""
        now = raw["capture"]["elements"]
        return i < len(now) and (now[i]["tag"], now[i]["name"]) == (c.elements[i].tag, c.elements[i].name)

    def _clicks(self, url: str, c: UxCapture, _keys: list[str]) -> None:
        """Things that show a hand and are neither a link nor a button."""
        found = [i for i, e in enumerate(c.elements) if not e.interactive and e.style.get("cursor") == "pointer"
                 and not DESTRUCTIVE.search(e.text) and not LOGOUT.search(e.text)]
        if found and not self.may_act:
            c.not_checked.append(f"{len(found)} element(s) that look clickable were not pressed, because nothing may be changed here")
            return
        for i in found[:MAX_CLICKS]:
            self._try(c, f"{c.elements[i].text[:60]!r}", lambda i=i: self._click(url, c, i))

    def _click(self, url: str, c: UxCapture, i: int) -> UxInteraction | None:
        s, page = self.s, self.s.page
        shot = None
        for wait in (0, 800):  # the second time on a fresh page, because its scripts may not have been ready
            if not self._same(self._fresh(url), c, i):
                return None
            page.wait_for_timeout(wait)
            look, activity = page.evaluate(LOOK), s.activity
            self._press(i)
            for _ in range(10):
                page.wait_for_timeout(150)
                try:
                    changed = s.activity != activity or page.evaluate(LOOK) != look
                except PlaywrightError as e:
                    if is_crash(e):
                        raise
                    changed = True  # it navigated while being read
                if changed:
                    for extra in self.s.context.pages:
                        if extra is not page:
                            extra.close()
                    return UxInteraction(kind="click", ref=c.elements[i].ref, outcome="reacted")
            shot = s.screenshot(f"{c.route} after pressing {c.elements[i].text[:60]}", mask=self.ctx.input.mask_selectors, role=self.role)
        return UxInteraction(kind="click", ref=c.elements[i].ref, outcome="unknown" if s.blocked_scripts else "silent", screenshot_evidence_id=shot)

    def _destructive(self, url: str, c: UxCapture, _keys: list[str]) -> None:
        found = [i for i, e in enumerate(c.elements) if e.interactive and e.visible and not e.disabled and not e.href
                 and e.landmark != "dialog" and REMOVES.search(e.name)]
        if not found:
            return
        if not self.may_try_destructive:
            c.not_checked.append(f"Whether {c.elements[found[0]].name!r} asks before it acts: destructive tests are not allowed here")
            return
        names: set[str] = set()
        for i in found:
            if c.elements[i].name not in names and len(names) < MAX_DESTRUCTIVE:
                names.add(c.elements[i].name)
                self._try(c, f"{c.elements[i].name!r}", lambda i=i: self._ask_first(url, c, i))

    def _ask_first(self, url: str, c: UxCapture, i: int) -> UxInteraction | None:
        """Presses it while no request can leave. A request that is tried without a question is the finding."""
        s, page = self.s, self.s.page
        sockets: list[Any] = []

        def note_socket(w: Any) -> None:
            sockets.append(w)

        page.on("websocket", note_socket)
        tried: list[str] = []

        def stop(route) -> None:
            tried.append(route.request.method)
            route.abort("blockedbyclient")

        try:
            if not self._same(self._fresh(url), c, i):
                return None
            if sockets or page.evaluate("() => !!navigator.serviceWorker?.controller"):
                c.not_checked.append(f"Whether {c.elements[i].name!r} asks before it acts: this page has a connection that cannot be held back")
                return None
            before, dialogs = page.evaluate(STATE), len(s.dialogs)
            page.route("**/*", stop)
            try:
                self._press(i)
                page.wait_for_timeout(900)
                after = page.evaluate(STATE)
                shot = s.screenshot(f"{c.route} after pressing {c.elements[i].name}", mask=self.ctx.input.mask_selectors, role=self.role)
            finally:
                page.unroute("**/*", stop)
        finally:
            page.remove_listener("websocket", note_socket)
        asked = (len(s.dialogs) > dialogs or after["dialogs"] > before["dialogs"] or after["buttons"] > before["buttons"]
                 or any(re.search(r"\bundo\b", t["text"], re.I) for t in after["texts"]))
        wrote = any(m not in ("GET", "HEAD", "OPTIONS") for m in tried)
        self.s.goto(url)  # away from whatever the page believes it has done
        return UxInteraction(kind="destructive", ref=c.elements[i].ref, screenshot_evidence_id=shot,
                             outcome="confirmed" if asked else "unconfirmed" if wrote else "unknown")


def capture_page(s: BrowserSession, url: str, role: str, act: bool) -> str:
    return UxAudit(s, role).run(url, route_of(url), act)
