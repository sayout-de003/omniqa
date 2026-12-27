"""Finds elements in the contract's priority order. A locator that matches nothing is a fault of the test."""

import re
import time

from omniqa_contracts.scenario import Target
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page

from ..errors import TestDefect


def describe(t: Target) -> str:
    if t.description:
        return t.description
    if t.role:
        return f"{t.role} {t.name!r}" if t.name else t.role
    return t.test_id or t.label or t.css or t.text or f"point {t.x:g},{t.y:g}"


def candidates(root: Page | Frame, t: Target) -> list[Locator]:
    out: list[Locator] = []
    if t.role:
        if t.name:
            out.append(root.get_by_role(t.role, name=t.name, exact=True))
            out.append(root.get_by_role(t.role, name=t.name))
        else:
            out.append(root.get_by_role(t.role))
    if t.test_id:
        quoted = t.test_id.replace("\\", "\\\\").replace('"', '\\"')
        out.append(root.locator(f'[data-testid="{quoted}"], [data-test="{quoted}"], [data-test-id="{quoted}"]'))
    if t.label:
        out += [root.get_by_label(t.label, exact=True), root.get_by_label(t.label)]
    if t.css:
        out.append(root.locator(t.css))
    if t.text:
        out += [root.get_by_text(t.text, exact=True), root.get_by_text(t.text)]
    return out


def matches(page: Page, t: Target, hidden_ok: bool = False) -> Locator | None:
    """The first candidate with exactly one visible match wins; otherwise the first match of the best candidate."""
    fallback: Locator | None = None
    for root in [page, *[f for f in page.frames if f is not page.main_frame][:5]]:
        for c in candidates(root, t):
            try:
                shown = c if hidden_ok else c.locator("visible=true")
                n = shown.count()
            except PlaywrightError as e:
                if "closed" in str(e) or "crashed" in str(e):
                    raise
                if "navigat" in str(e) or "context was destroyed" in str(e) or "detached" in str(e):
                    return None  # the caller looks again
                raise TestDefect(f"Invalid locator for {describe(t)}: {str(e).splitlines()[0][:200]}") from None
            if n == 1:
                return shown
            if n and fallback is None:
                fallback = shown.first
        if fallback is not None:
            return fallback
    return None


def find(page: Page, t: Target, timeout: float = 6, hidden_ok: bool = False) -> Locator:
    end = time.monotonic() + timeout
    only_point = not (t.role or t.test_id or t.label or t.css or t.text)
    while not only_point:
        if (found := matches(page, t, hidden_ok)) is not None:
            return found
        if time.monotonic() >= end:
            break
        page.wait_for_timeout(100)
    if t.x is not None and t.y is not None:
        return at_point(page, t)
    raise TestDefect(f"No element matches {describe(t)}")


def at_point(page: Page, t: Target) -> Locator:
    """Coordinates are the last resort, and only if what is there now still looks like the intended control."""
    css = page.evaluate(r"""([x, y]) => { let e = document.elementFromPoint(x, y);
      e = e?.closest('a,button,input,select,textarea,summary,label,[role],[onclick]') || e;
      if (!e) return null; const p = [];
      for (let n = e; n && n !== document.documentElement; n = n.parentElement)
        p.unshift(`${n.tagName.toLowerCase()}:nth-child(${n.parentElement ? [...n.parentElement.children].indexOf(n) + 1 : 1})`);
      return [p.join(' > '), (e.innerText || e.value || e.getAttribute('aria-label') || '').trim()]; }""", [t.x, t.y])
    if not css:
        raise TestDefect(f"There is nothing at point {t.x:g},{t.y:g}")
    wanted = t.name or t.text or t.label or t.description
    if wanted and not re.search(re.escape(wanted), css[1], re.I):
        raise TestDefect(f"The element at {t.x:g},{t.y:g} is not {wanted!r}")
    return page.locator(css[0])
