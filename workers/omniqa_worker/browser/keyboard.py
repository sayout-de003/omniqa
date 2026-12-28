"""Keyboard-only audit: the page is used with Tab, Shift+Tab, Enter and Escape, as someone without a mouse would.

What is measured directly, such as a focus that no key moves on, is reported with the oracle `measured`. What rests on a
convention (a dialog closes with Escape) or could have an equivalent elsewhere on the page has the oracle `heuristic`,
and the control plane treats it as a possible defect only.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from omniqa_contracts.enums import EvidenceLevel, Severity
from omniqa_contracts.scenario import Target
from playwright.sync_api import Error as PlaywrightError

from ..errors import TestDefect
from .dom import COMMON, FOCUS
from .focus import focus_shown
from .locate import describe, find
from .session import BrowserSession, is_crash

MAX_PRESSES = 250
MAX_REPORTED = 8
MAX_DIALOGS = 5
CRITERIA = {"wcag211": "WCAG 2.1.1 Keyboard (A)", "wcag212": "WCAG 2.1.2 No Keyboard Trap (A)",
            "wcag243": "WCAG 2.4.3 Focus Order (A)", "wcag247": "WCAG 2.4.7 Focus Visible (AA)"}
# Never pressed by an audit, whatever it opens.
UNSAFE = re.compile(r"delete|remove|destroy|pay|purchase|buy|order|submit|send|publish|deploy|log ?out|sign ?out", re.I)

# Lists the controls a visitor can see. `tabbable` is what the browser itself says; `group` marks widgets in which only one
# member takes Tab and the arrow keys do the rest (radio buttons, tabs, menus, grids).
COLLECT = "() => {" + COMMON + FOCUS + r"""
  const off = e => e.disabled || e.getAttribute('aria-disabled') === 'true' || !!e.closest('[inert]') || !!e.closest('fieldset[disabled]');
  const roving = '[role=tab],[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=option],[role=radio],[role=treeitem],[role=gridcell]';
  const owner = '[role=tablist],[role=menu],[role=menubar],[role=listbox],[role=radiogroup],[role=tree],[role=grid],[role=toolbar],[role=combobox]';
  const modal = [...document.querySelectorAll('dialog[open],[aria-modal=true]')].filter(visible).pop();
  const list = [...document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,summary,[contenteditable=""],[contenteditable=true],'
    + '[role=button],[role=link],[role=checkbox],[role=switch],[role=slider],[role=combobox],[onclick],[tabindex],' + roving)]
    .filter(e => visible(e) && !off(e) && (!modal || modal.contains(e)));
  const native = e => /^(A|BUTTON|INPUT|SELECT|TEXTAREA|SUMMARY)$/.test(e.tagName);
  // A clickable container around a real control, or text inside one, is reached through that control.
  const items = list.filter(e => native(e) || e.tabIndex >= 0 || (!e.querySelector('a[href],button,input,select,textarea,[tabindex]') && !e.parentElement.closest('a[href],button,label')));
  window.__omniqa_keys = items;
  return items.slice(0, 400).map((e, i) => { const box = e.closest(owner), radio = e.type === 'radio' && e.name;
    return { i, say: sayFocus(e), tabbable: e.tabIndex >= 0, interactive: native(e) || e.hasAttribute('onclick') || !!e.getAttribute('role') || e.isContentEditable,
      group: radio ? 'radio:' + (e.form ? [...document.forms].indexOf(e.form) : '') + e.name : (e.matches(roving) && box) || (box && e.tabIndex < 0) ? 'box:' + [...document.querySelectorAll(owner)].indexOf(box) : null,
      frame: e.tagName === 'IFRAME' }; });
}"""

WHERE = "() => {" + FOCUS + r"""
  const e = deepActive(), all = window.__omniqa_keys || [];
  if (!e) return null;
  let i = all.indexOf(e);
  if (i < 0) { let h = e; while (i < 0 && h) { h = h.getRootNode().host; i = h ? all.indexOf(h) : -1; } }
  const d = e.closest('dialog[open],[role=dialog],[role=alertdialog],[aria-modal=true]');
  return { ...focusInfo(e), i, in_dialog: !!d };
}"""

# A dialog, wherever it is, and how the focus relates to it.
DIALOG_STATE = "() => {" + COMMON + FOCUS + r"""
  const d = [...document.querySelectorAll(DIALOG)].filter(visible).pop();
  const e = deepActive();
  if (!d) return { open: false, back: e ? e === window.__omniqa_opener || !!window.__omniqa_opener?.contains(e) : false, say: e ? sayFocus(e) : 'nothing' };
  return { open: true, name: clean(d.getAttribute('aria-label') || d.querySelector('h1,h2,h3,[role=heading]')?.innerText) || 'dialog',
    modal: d.getAttribute('aria-modal') === 'true' || d.matches(':modal'), inside: !!e && (d === e || d.contains(e)),
    nothing: !e, say: e ? sayFocus(e) : 'nothing', stops: d.querySelectorAll('a[href],button,input,select,textarea,[tabindex="0"]').length };
}"""
OPENERS = "() => {" + COMMON + r"""
  return [...document.querySelectorAll('[aria-haspopup=dialog],[data-bs-toggle=modal],[data-toggle=modal],[command=show-modal]')]
    .filter(e => visible(e) && !e.disabled && e.id).map(e => ({ css: '#' + CSS.escape(e.id), description: clean(e.innerText) || e.id })).slice(0, 10); }"""

Note = Callable[..., None]


@dataclass
class Walk:
    """What pressing Tab repeatedly did."""

    controls: list[dict[str, Any]]
    stops: list[dict[str, Any] | None] = field(default_factory=list)  # one for each press; None = no element has the focus

    @property
    def visited(self) -> set[int]:
        return {s["i"] for s in self.stops if s and s["i"] >= 0}

    def missed(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """(controls that Tab should reach but did not, controls that no key reaches)."""
        done = {c["group"] for c in self.controls if c["i"] in self.visited and c["group"]}
        rest = [c for c in self.controls if c["i"] not in self.visited and c["interactive"] and c["group"] not in done]
        return [c for c in rest if c["tabbable"]], [c for c in rest if not c["tabbable"] and not c["group"]]

    def loop(self) -> list[int]:
        """The controls the focus goes round in at the end, when it never leaves them. Empty = no such loop."""
        tail = [s["i"] if s else None for s in self.stops]
        for size in range(1, len(tail) // 3 + 1):
            last = tail[-size:]
            if None not in last and tail[-3 * size:] == last * 3:
                return last
        return []


class KeyboardAudit:
    def __init__(self, s: BrowserSession, note: Note, route: str):
        self.s, self.page, self.note, self.route = s, s.page, note, route

    def _problem(self, kind: str, what: str, title: str, detail: str, severity: Severity, criterion: str, *,
                 measured: bool = False, picture: bool = True, **data: Any) -> None:
        shot = self.s.screenshot(title) if picture else None
        self.note(kind, f"{kind}:{self.route}:{what}", title, f"{detail} {'' if measured else 'Related: '}{CRITERIA[criterion]}.", severity, [shot],
                  EvidenceLevel.RUNTIME, wcag=[criterion], oracle="measured" if measured else "heuristic", **data)

    def _press(self, key: str) -> None:
        self.page.keyboard.press(key)
        self.page.wait_for_timeout(40)

    # ---- Tab order
    def walk(self) -> Walk:
        w = Walk(self.page.evaluate(COLLECT))
        limit = min(2 * len(w.controls) + 12, MAX_PRESSES)
        seen_first: int | None = None
        for _ in range(limit):
            self.s.ctx.check_cancelled()
            self._press("Tab")
            w.stops.append(self.page.evaluate(WHERE))
            now = w.stops[-1]
            if now is None or now["i"] < 0:
                continue
            if seen_first is None:
                seen_first = now["i"]
            elif now["i"] == seen_first and len(w.visited) > 1 and not w.missed()[0]:
                break  # once round, and nothing was left out
        return w

    def run(self, openers: list[Target]) -> dict[str, Any]:
        if self.s.browser_name == "webkit":  # Safari leaves links out of the Tab order unless a setting is on
            return {"skipped": "WebKit does not put links in the Tab order, so the result would mislead"}
        url = self.page.url
        w = self.walk()
        tabbable_missed, unreachable = w.missed()
        trap = self._trap(w, tabbable_missed)
        if not trap:
            for c in unreachable[:MAX_REPORTED]:
                self._problem("keyboard_unreachable", c["say"], f"{c['say']!r} on {self.route} cannot be reached with the keyboard",
                              "It reacts to the mouse but never receives the focus.", Severity.MEDIUM, "wcag211", control=c["say"])
        self._focus_visible(w)
        if self.page.url != url or trap:
            self.s.goto(url)
        dialogs = self._dialogs(url, openers)
        order = [s["say"] for s in w.stops if s and s["i"] >= 0]
        return {"controls": len(w.controls), "reached": len(w.visited), "unreachable": len(unreachable),
                "not_reached_in_limit": 0 if trap else len(tabbable_missed), "dialogs": dialogs,
                "tab_order": list(dict.fromkeys(order))[:60]}

    def _trap(self, w: Walk, missed: list[dict[str, Any]]) -> bool:
        """The focus goes round in a few controls although others wait. It is a trap only if neither Shift+Tab nor
        Escape followed by Tab leads out; a text editor that uses Tab itself is allowed as long as one of them works."""
        loop, last = set(w.loop()), w.stops[-1] if w.stops else None
        if not loop or last is None or last["in_dialog"] or last["frame"]:  # a dialog is meant to hold the focus
            return False
        # Going round is normal at the end of a page. It is not when a control that can take the focus waits beyond the loop.
        missed = [c for c in missed if not min(loop) <= c["i"] <= max(loop) and self.page.evaluate(
            "i => { const e = window.__omniqa_keys[i]; e.focus(); return document.activeElement === e; }", c["i"])]
        self.page.evaluate("i => window.__omniqa_keys[i]?.focus()", last["i"])
        if not missed or -1 in loop:
            return False
        for keys in (["Shift+Tab"] * (len(loop) + 1), ["Escape", *["Tab"] * (len(loop) + 1)]):
            for key in keys:
                self._press(key)
                now = self.page.evaluate(WHERE)
                if now is None or now["i"] not in loop:
                    return False
        names = [c["say"] for c in w.controls if c["i"] in loop]
        self._problem("focus_trap", names[0], f"The keyboard focus cannot leave {names[0]!r} on {self.route}",
                      f"Tab, Shift+Tab and Escape all keep the focus on: {', '.join(names[:5])}. {len(missed)} other controls "
                      f"are out of reach, for example {missed[0]['say']!r}.", Severity.HIGH, "wcag212", measured=True, controls=names)
        return True

    # ---- visible focus
    def _focus_visible(self, w: Walk) -> None:
        """Elements without an outline or a text cursor are compared by picture, with and without the focus."""
        first: dict[int, dict[str, Any]] = {}
        for s in w.stops:
            if s and s["i"] >= 0 and not s["frame"]:
                first.setdefault(s["i"], s)
        bad = []
        for s in [x for x in first.values() if not (x["visible"] and x["sign"])][:40]:
            self.page.evaluate("i => window.__omniqa_keys?.[i]?.focus()", s["i"])
            shown, why = focus_shown(self.page)
            if shown is False and why != "no element has the focus":
                bad.append((s["say"], why))
                if len(bad) == MAX_REPORTED:
                    break
        if bad:  # usually one style rule causes all of them
            self._problem("focus_not_visible", "", f"The keyboard focus cannot be seen on {self.route}",
                          f"{len(bad)} control(s), for example: {'; '.join(why for _, why in bad[:3])}.", Severity.MEDIUM,
                          "wcag247", controls=[say for say, _ in bad])

    # ---- dialogs
    def _dialogs(self, url: str, openers: list[Target]) -> int:
        found = [Target.model_validate(x) for x in self.page.evaluate(OPENERS)]
        checked = 0
        for target in [*openers, *found][: MAX_DIALOGS * 2]:
            if checked == MAX_DIALOGS:
                break
            if UNSAFE.search(target.name or "") or UNSAFE.search(target.description):
                continue
            self.s.ctx.check_cancelled()
            try:
                checked += self._dialog(target)
            except TestDefect:
                pass  # the control is not on the page this time
            except PlaywrightError as e:
                if is_crash(e):
                    raise
            self.s.goto(url)
        return checked

    def _dialog(self, target: Target) -> bool:
        page, label = self.page, describe(target)
        opener = find(page, target, timeout=2)
        opener.evaluate("e => { window.__omniqa_opener = e; }")
        if self._state()["open"]:
            return False
        opener.focus()
        self._press("Enter")
        for _ in range(15):
            state = self._state()
            if state["open"]:
                break
            page.wait_for_timeout(100)
        else:
            return False
        page.wait_for_timeout(400)  # libraries move the focus after an animation
        state = self._state()
        if not state["open"]:
            return False
        name = state["name"]
        if not state["inside"]:
            self._problem("dialog_focus", f"{name}:open", f"The dialog {name!r} on {self.route} does not take the focus",
                          f"After opening it with {label}, the focus is on {state['say']}, outside the dialog.", Severity.MEDIUM, "wcag243",
                          dialog=name)
        elif state["modal"]:
            self._stays_inside(name, state["stops"])
        self._press("Escape")
        page.wait_for_timeout(400)
        after = self._state()
        if after["open"]:
            self._problem("dialog_escape", name, f"Escape does not close the dialog {name!r} on {self.route}",
                          "Keyboard users expect Escape to close a dialog.", Severity.LOW, "wcag212", dialog=name)
        elif not after["back"]:
            self._problem("dialog_focus", f"{name}:close", f"Closing the dialog {name!r} on {self.route} loses the focus",
                          f"The focus should go back to {label}, but it is on {after['say']}.", Severity.LOW, "wcag243", dialog=name)
        return True

    def _state(self) -> dict[str, Any]:
        return self.page.evaluate(DIALOG_STATE)

    def _stays_inside(self, name: str, stops: int) -> None:
        for _ in range(min(stops + 2, 40)):
            self._press("Tab")
            now = self._state()
            if not now["open"]:
                return
            # A native dialog lets the focus go to the browser's own toolbar; the page then has no focused element.
            if not now["inside"] and not now["nothing"]:
                self._problem("dialog_focus", f"{name}:leaves", f"Tab leaves the open dialog {name!r} on {self.route}",
                              f"The focus went to {now['say']}, behind the dialog.", Severity.MEDIUM, "wcag243", dialog=name)
                return
