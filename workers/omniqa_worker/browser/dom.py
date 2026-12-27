"""JavaScript that reads the page. It never changes it."""

COMMON = r"""
const visible = e => { const s = getComputedStyle(e), r = e.getBoundingClientRect();
  return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none' && +s.opacity > 0.05; };
const clean = s => (s || '').replace(/\s+/g, ' ').trim().slice(0, 120);
const DIALOG = 'dialog[open], [role=dialog], [role=alertdialog], [aria-modal=true]';
"""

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
  return [location.href, d, flags, fields, media, n, document.documentElement.className, document.body?.className,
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
  const clipped = [...document.body.querySelectorAll('button,a,h1,h2,h3,label,th,td,p,span')].filter(visible).slice(0, 1500)
    .filter(e => { const s = getComputedStyle(e); return !e.children.length && /hidden|clip/.test(s.overflowX) && s.textOverflow !== 'ellipsis' && e.scrollWidth > e.clientWidth + 3 && !e.title; })
    .slice(0, 5).map(say);
  return { overflow: over, wide, covered: covered.slice(0, 5), clipped,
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
