"""JavaScript that reads the page. It never changes the document; only the focus checks move the focus."""

COMMON = r"""
const visible = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect();
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity > 0.05; };
const clean = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 120);
const DIALOG = 'dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]';
"""

# Effects of a control that leave the page as it is: the print dialog, the clipboard, a new window, sound, full screen.
# Each one is counted and then happens as usual.
EFFECTS = r"""(() => { let n = 0;
  Object.defineProperty(window, '__omniqa_effects', { get: () => n });
  const count = (o, name) => { const f = o && o[name]; if (typeof f !== 'function') return;
    try { o[name] = function (...a) { n++; return f.apply(this, a); }; } catch {} };
  count(window, 'print'); count(window, 'open');
  const clip = window.Clipboard && Clipboard.prototype; for (const f of ['write', 'writeText', 'read', 'readText']) count(clip, f);
  count(window.Navigator && Navigator.prototype, 'share');
  count(window.HTMLMediaElement && HTMLMediaElement.prototype, 'play');
  count(window.Element && Element.prototype, 'requestFullscreen');
  for (const e of ['copy', 'cut', 'fullscreenchange']) addEventListener(e, () => { n++; }, true);
})()"""

# Whether the page treats the visitor as signed in: it offers to sign out, or shows who they are.
SIGNED_IN = r"""user => [...document.querySelectorAll('a,button,input[type=submit]')].some(e =>
    /\b(log|sign)[\s_-]?(out|off)\b/i.test((e.innerText || e.value || '') + ' ' + (e.getAttribute('href') || '')))
  || (user.length > 3 && document.body.innerText.toLowerCase().includes(user.toLowerCase()))"""

# What counts as a visible change after an action.
FINGERPRINT = "() => {" + COMMON + r"""
  const d = [...document.querySelectorAll(DIALOG)].filter(visible).length;
  const flags = [...document.querySelectorAll('[aria-expanded],[aria-selected],[aria-pressed],[aria-checked],[open]')]
    .slice(0, 500).map(e => ['aria-expanded','aria-selected','aria-pressed','aria-checked','open']
      .map(a => e.getAttribute(a) ?? '-').join('')).join('|');
  const fields = [...document.querySelectorAll('input,select,textarea')].slice(0, 300)
    .map(e => e.type === 'password' ? e.value.length : e.type === 'checkbox' || e.type === 'radio' ? e.checked : e.value).join('|');
  const media = [...document.querySelectorAll('video,audio')].map(e => e.paused).join();
  const shown = document.body ? document.body.innerText : '';
  const n = document.querySelectorAll('*').length;
  return [location.href, d, flags, fields, media, n, window.__omniqa_effects || 0, document.documentElement.className, document.body?.className,
          document.documentElement.dataset.theme, Math.round(scrollY / 50), shown].join('\u0001');
}"""

INVENTORY = "() => {" + COMMON + r"""
  const labelOf = e => {
    const by = e.getAttribute('aria-labelledby');
    if (by) { const t = by.split(/\s+/).map(i => document.getElementById(i)?.textContent || '').join(' '); if (clean(t)) return clean(t); }
    if (e.getAttribute('aria-label')) return clean(e.getAttribute('aria-label'));
    if (e.labels && e.labels.length) return clean([...e.labels].map(l => {
      const c = l.cloneNode(true); c.querySelectorAll('select,textarea,input,button').forEach(x => x.remove()); return c.textContent; }).join(' '));
    return '';
  };
  const nameOf = e => labelOf(e)
    || (/^(submit|button|reset)$/.test(e.type) && e.tagName === 'INPUT' ? clean(e.value) || (e.type === 'submit' ? 'Submit' : e.type === 'reset' ? 'Reset' : '') : '')
    || (/^(INPUT|SELECT|TEXTAREA)$/.test(e.tagName) ? '' : clean(e.innerText) || clean(e.querySelector('img[alt]')?.alt)
        || clean(e.querySelector('svg title')?.textContent))
    || clean(e.getAttribute('title')) || clean(e.getAttribute('placeholder'));
  const css = e => {
    const q = v => CSS.escape(v);
    const one = s => { try { return document.querySelectorAll(s).length === 1; } catch { return false; } };
    if (e.id && !/\d{3,}|:/.test(e.id) && one('#' + q(e.id))) return '#' + q(e.id);
    const n = e.getAttribute('name'), t = e.tagName.toLowerCase();
    if (n && one(`${t}[name="${q(n)}"]`)) return `${t}[name="${q(n)}"]`;
    const path = [];
    for (let x = e; x && x !== document.documentElement; x = x.parentElement) {
      if (x !== e && x.id && !/\d{3,}|:/.test(x.id) && one('#' + q(x.id))) { path.unshift('#' + q(x.id)); break; }
      const same = x.parentElement ? [...x.parentElement.children].filter(c => c.tagName === x.tagName) : [x];
      path.unshift(x.tagName.toLowerCase() + (same.length > 1 ? `:nth-of-type(${same.indexOf(x) + 1})` : ''));
    }
    return path.join(' > ');
  };
  const roleOf = (e, kind) => e.getAttribute('role') || ({button: 'button', link: 'link', checkbox: 'checkbox', radio: 'radio',
    select: e.multiple ? 'listbox' : 'combobox', textarea: 'textbox'})[kind]
    || (kind === 'input' ? ({number: 'spinbutton', search: 'searchbox', range: 'slider', email: 'textbox', text: 'textbox',
        tel: 'textbox', url: 'textbox'})[e.type] || null : null);
  const kindOf = e => {
    const t = e.tagName, r = e.getAttribute('role');
    if (t === 'INPUT') return ({checkbox: 'checkbox', radio: 'radio', file: 'file', submit: 'button', button: 'button', reset: 'button', image: 'button'})[e.type] || 'input';
    if (t === 'SELECT') return 'select';
    if (t === 'TEXTAREA') return 'textarea';
    if (t === 'BUTTON' || t === 'SUMMARY') return 'button';
    if (t === 'A') return r === 'button' ? 'button' : 'link';
    if (/^menuitem|^tab$/.test(r || '')) return 'menu';
    if (r === 'link') return 'link';
    if (r === 'checkbox' || r === 'switch') return 'checkbox';
    if (r === 'button') return 'button';
    return 'other';
  };
  const dialogs = [...document.querySelectorAll(DIALOG)].filter(visible);
  const top = dialogs[dialogs.length - 1] || null;
  const forms = [...document.forms];
  const found = [...document.querySelectorAll('a[href],button,summary,input:not([type=hidden]),select,textarea,'
    + '[role=button],[role=link],[role=menuitem],[role=tab],[role=checkbox],[role=switch],[onclick]')]
    .filter(e => visible(e) || (e.type === 'file' && e.isConnected)).slice(0, 400);
  const index = new Map(found.map((e, i) => [e, i]));
  const controls = found.map(e => {
    const kind = kindOf(e), name = nameOf(e), attrs = {};
    for (const a of ['min','max','step','minlength','maxlength','pattern','accept','placeholder','autocomplete','aria-expanded','aria-haspopup','target','download'])
      if (e.hasAttribute(a)) attrs[a] = e.getAttribute(a).slice(0, 200);
    if (e.tagName === 'SELECT' && e.value) attrs.selected = e.value.slice(0, 200);
    let form = e.form ? forms.indexOf(e.form) : -1;
    return { kind, name, role: roleOf(e, kind), css: css(e), test_id: e.dataset.testid || e.dataset.test || null,
      test_attr: e.dataset.testid ? 'data-testid' : 'data-test', label: labelOf(e),
      href: e.tagName === 'A' ? e.href : null, raw_href: e.getAttribute('href'),
      input_type: e.tagName === 'INPUT' || e.tagName === 'BUTTON' ? e.type : null,
      field_name: e.getAttribute('name') || e.id || null, required: !!e.required || e.getAttribute('aria-required') === 'true',
      disabled: !!e.disabled || e.getAttribute('aria-disabled') === 'true',
      options: e.tagName === 'SELECT' ? [...e.options].slice(0, 50).map(o => o.value) : [],
      attributes: attrs, form, in_nav: !!e.closest('nav,header,[role=navigation],aside'),
      in_dialog: !!top && top.contains(e), reachable: !top || top.contains(e) };
  });
  return {
    url: location.href, title: clean(document.title), heading: clean(document.querySelector('h1,h2,[role=heading]')?.innerText),
    dialogs: dialogs.map(d => labelOf(d) || clean(d.querySelector('h1,h2,h3,[role=heading]')?.innerText) || 'dialog'),
    text: (document.body?.innerText || '').replace(/\n{2,}/g, '\n').slice(0, 2000), controls,
    forms: forms.map((f, i) => ({ index: i, visible: visible(f), name: labelOf(f) || clean(f.querySelector('legend,h1,h2,h3')?.innerText) || f.getAttribute('name') || f.id || '',
      method: (f.getAttribute('method') || 'get').toLowerCase(), action: f.action && typeof f.action === 'string' ? f.action : location.href,
      submit: (() => { const s = [...f.elements].find(x => (x.type === 'submit' || x.type === 'image') && visible(x)); return s && index.has(s) ? index.get(s) : null; })() })),
    broken_images: [...document.images].filter(i => i.complete && i.naturalWidth === 0 && i.currentSrc && visible(i)).map(i => i.currentSrc).slice(0, 20),
  };
}"""

LAYOUT = "() => {" + COMMON + r"""
  const w = document.documentElement.clientWidth, over = document.documentElement.scrollWidth - w;
  const say = e => (e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + (e.classList[0] ? '.' + e.classList[0] : '') + ' ' + clean(e.innerText).slice(0, 40)).trim();
  const wide = over > 4 ? [...document.body.querySelectorAll('*')].filter(visible).filter(e => e.getBoundingClientRect().right + scrollX > w + 4)
    .filter(e => ![...e.children].some(c => c.getBoundingClientRect().right + scrollX > w + 4)).slice(0, 5).map(say) : [];
  const covered = [], modal = [...document.querySelectorAll(DIALOG)].some(visible);
  if (!modal) for (const e of [...document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea')].filter(visible).slice(0, 300)) {
    const r = e.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2;
    if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight || r.width < 4 || r.height < 4) continue;
    const t = document.elementFromPoint(x, y);
    if (!t || t === e || e.contains(t) || t.contains(e) || t.closest('label')?.control === e) continue;
    const s = getComputedStyle(t.closest('[style*=fixed]') || t);
    if (s.position === 'fixed' || s.position === 'sticky') continue;
    covered.push([say(e), say(t)]);
  }
  // Text drawn over other text. Only the boxes of the text itself count, not those of the elements around it.
  const see = e => { for (let x = e; x && x !== document.body; x = x.parentElement) { const s = getComputedStyle(x);
      if (+s.opacity <= 0.05 || s.position === 'fixed' || s.position === 'sticky' || x.getAttribute('aria-hidden') === 'true' || /inset\((50|100)%|rect\(0/.test(s.clipPath + s.clip)) return false; }
    return visible(e); };
  const texts = modal ? [] : [...document.body.querySelectorAll('*')].filter(e => !/^(SCRIPT|STYLE|OPTION|NOSCRIPT)$/.test(e.tagName)
      && [...e.childNodes].some(n => n.nodeType === 3 && n.data.trim())).slice(0, 1500).filter(see).slice(0, 600).map(e => {
    const n = [...e.childNodes].find(c => c.nodeType === 3 && c.data.trim()), g = document.createRange(); g.selectNodeContents(n);
    const clip = e.getBoundingClientRect(), b = g.getBoundingClientRect(), hides = getComputedStyle(e).overflow !== 'visible';
    return { e, l: hides ? Math.max(b.left, clip.left) : b.left, r: hides ? Math.min(b.right, clip.right) : b.right, t: b.top, b: b.bottom }; });
  const overlaps = [];
  for (let i = 0; i < texts.length && overlaps.length < 5; i++) for (let j = i + 1; j < texts.length; j++) {
    const a = texts[i], c = texts[j], x = Math.min(a.r, c.r) - Math.max(a.l, c.l), y = Math.min(a.b, c.b) - Math.max(a.t, c.t);
    if (x <= 4 || y <= 4 || a.e.contains(c.e) || c.e.contains(a.e)) continue;
    const least = Math.min((a.r - a.l) * (a.b - a.t), (c.r - c.l) * (c.b - c.t));
    if (least > 0 && x * y > 0.3 * least) { overlaps.push([say(a.e), say(c.e)]); break; }
  }
  const clipped = [...document.body.querySelectorAll('button,a,h1,h2,h3,label,th,td,p,span')].filter(visible).slice(0, 1500)
    .filter(e => { const s = getComputedStyle(e); return !e.children.length && /hidden|clip/.test(s.overflowX) && s.textOverflow !== 'ellipsis' && e.scrollWidth > e.clientWidth + 3 && !e.title; })
    .slice(0, 5).map(say);
  return { overflow: over, wide, covered: covered.slice(0, 5), clipped, overlaps,
    broken_images: [...document.images].filter(i => i.complete && i.naturalWidth === 0 && i.currentSrc && visible(i)).map(i => i.currentSrc).slice(0, 20) };
}"""

# Installed before any page script runs.
VITALS_INIT = r"""(() => { if (window.top !== window) return; const v = { lcp: null, cls: 0, long_tasks: 0 };
  Object.defineProperty(window, '__omniqa_vitals', { value: v });
  const on = (type, f) => { try { new PerformanceObserver(l => l.getEntries().forEach(f)).observe({ type, buffered: true }); } catch {} };
  on('largest-contentful-paint', e => { v.lcp = e.startTime; });
  on('layout-shift', e => { if (!e.hadRecentInput) v.cls += e.value; });
  on('longtask', e => { v.long_tasks += e.duration; }); })()"""

VITALS = r"""() => { const n = performance.getEntriesByType('navigation')[0] || {}, r = performance.getEntriesByType('resource'),
  p = performance.getEntriesByName('first-contentful-paint')[0], v = window.__omniqa_vitals || {};
  return { ttfb_ms: n.responseStart ?? null, dom_content_loaded_ms: n.domContentLoadedEventEnd ?? null, load_ms: n.loadEventEnd || null,
    fcp_ms: p ? p.startTime : null, lcp_ms: v.lcp ?? null, cls: v.cls ?? null, long_task_ms: v.long_tasks ?? null,
    requests: r.length + 1, transfer_bytes: r.reduce((a, e) => a + (e.transferSize || 0), n.transferSize || 0),
    script_bytes: r.filter(e => e.initiatorType === 'script').reduce((a, e) => a + (e.transferSize || 0), 0) }; }"""

FIELD_INVALID = r"""e => { const seen = x => x && x.getClientRects().length && x.innerText.trim();
  if (e.getAttribute('aria-invalid') === 'true') return 'marked aria-invalid';
  if (e.willValidate && !e.checkValidity()) return 'browser validation: ' + e.validationMessage;
  for (const a of ['aria-errormessage', 'aria-describedby']) for (const id of (e.getAttribute(a) || '').split(/\s+/).filter(Boolean)) {
    const x = document.getElementById(id); if (seen(x) && (a === 'aria-errormessage' || /error|invalid|required|must|valid/i.test(x.innerText + x.className))) return x.innerText.trim(); }
  let box = e.parentElement;
  for (let i = 0; i < 2 && box; i++, box = box.parentElement) {
    if (box.querySelectorAll('input:not([type=hidden]),select,textarea').length > 1) break;
    const x = [...box.querySelectorAll('[class*=error i],[class*=invalid i],[role=alert]')].find(y => y !== e && seen(y));
    if (x) return x.innerText.trim(); }
  return null; }"""

# Movement that goes on although the visitor asked for less of it. Small spinners are left out.
MOTION = "() => {" + COMMON + r"""
  const moves = /^(transform|translate|rotate|scale|left|right|top|bottom|margin.*|backgroundPosition.*|offsetDistance)$/;
  const out = [];
  for (const a of document.getAnimations()) {
    const e = a.effect && a.effect.target, t = a.effect && a.effect.getComputedTiming();
    if (!e || a.playState !== 'running' || !visible(e) || !(t.endTime === Infinity || t.endTime > 5000)) continue;
    const r = e.getBoundingClientRect();
    if (r.width < 48 && r.height < 48) continue;
    if (a.effect.getKeyframes().some(k => Object.keys(k).some(p => moves.test(p)))) out.push((e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + ' ' + clean(e.innerText).slice(0, 40)).trim());
  }
  for (const v of document.querySelectorAll('video[autoplay]')) if (!v.paused && visible(v)) out.push('video' + (v.id ? '#' + v.id : ''));
  return [...new Set(out)].slice(0, 10); }"""

# What shows the focus. `sign` is set when no picture is needed: an outline, or the caret of a text field.
# A control hidden on purpose, such as a styled checkbox, is represented by its label.
FOCUS = r"""
  const deepActive = () => { let e = document.activeElement; while (e && e.shadowRoot && e.shadowRoot.activeElement) e = e.shadowRoot.activeElement;
    return e === document.body || e === document.documentElement ? null : e; };
  const seen = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect();
    if (r.width < 2 || r.height < 2 || s.visibility === 'hidden' || +s.opacity <= 0.05 || /inset\((50|100)%|rect\(0/.test(s.clipPath + s.clip)) return false;
    return r.right > 0 && r.bottom > 0 && r.left < innerWidth && r.top < innerHeight; };
  const nameOf = e => (e.getAttribute('aria-label') || e.innerText || e.value && e.type !== 'password' && e.type !== 'text' && e.value || e.title || e.name || e.id || '')
    .toString().replace(/\s+/g, ' ').trim().slice(0, 80);
  const sayFocus = e => (e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + ' ' + nameOf(e)).trim();
  const TEXT = /^(text|search|email|url|tel|password|number|date|datetime-local|time|month|week)$/;
  const focusInfo = e => { if (!e) return null;
    const shownBy = seen(e) ? e : [e.labels && e.labels[0], e.closest('label'), e.parentElement].find(x => x && seen(x));
    const s = getComputedStyle(e), solid = !/^rgba\(.*,\s*0\)$|^transparent$/.test(s.outlineColor);
    const outline = s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0 && solid;
    const caret = e.isContentEditable || e.tagName === 'TEXTAREA' || (e.tagName === 'INPUT' && TEXT.test(e.type));
    const box = (shownBy || e).getBoundingClientRect();
    return { say: sayFocus(e), frame: /^(IFRAME|FRAME)$/.test(e.tagName), visible: !!shownBy,
      sign: shownBy === e && (outline ? 'outline' : caret ? 'caret' : null) || null,
      box: { x: box.x, y: box.y, width: box.width, height: box.height }, view: [innerWidth, innerHeight] }; };
"""
FOCUS_NOW = "() => {" + FOCUS + " return focusInfo(deepActive()); }"
# The focus is taken away for one picture and put back.
FOCUS_AWAY = "() => {" + FOCUS + " window.__omniqa_focus = deepActive(); window.__omniqa_focus?.blur(); }"
FOCUS_BACK = "() => { window.__omniqa_focus?.focus({ preventScroll: true }); delete window.__omniqa_focus; }"
