"""Performs steps as someone who has no mouse: Tab and the arrow keys to get there, Enter, Space and typing to act.

A control that these keys do not reach blocks the step. Whether that is a defect is for the keyboard audit to say, which
looks at the whole page; here it only means that the scenario could not be carried out this way.
"""

from typing import Any

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator

from ..errors import TestDefect
from .dom import FOCUS
from .session import BrowserSession, is_crash

MAX_PRESSES = 400
_DIRECT = {"date", "time", "datetime-local", "month", "week", "color", "range"}

# The control that a person means by this element: itself, the control around it, or the only one inside it.
_OWN = FOCUS + r"""
  const LIST = 'a[href],button,input:not([type=hidden]),select,textarea,summary,[contenteditable=""],[contenteditable=true],[tabindex],'
    + '[role=button],[role=link],[role=checkbox],[role=switch],[role=tab],[role=menuitem],[role=option],[role=radio]';
  const own = e => { const label = e.closest('label'); if (label && label.control) return label.control;
    const around = e.closest(LIST); if (around) return around;
    const inside = e.querySelectorAll(LIST); return inside.length === 1 ? inside[0] : e; };
  const here = c => { const a = deepActive(); return !!a && (window.top === window || document.hasFocus()) && (a === c || !!(c.shadowRoot && c.shadowRoot.contains(a))); };
  const groupOf = c => { if (!c) return null;
    if (c.type === 'radio' && c.name) return [...document.querySelectorAll('input[type=radio]')].filter(x => x.name === c.name && x.form === c.form && !x.disabled);
    const box = c.closest('[role=tablist],[role=menu],[role=menubar],[role=listbox],[role=radiogroup],[role=tree],[role=grid],[role=toolbar]');
    return box ? [...box.querySelectorAll('[role=tab],[role=menuitem],[role=menuitemradio],[role=menuitemcheckbox],[role=option],[role=radio],[role=treeitem],[role=gridcell],button')] : null; };
"""
_STATE = "e => {" + _OWN + r"""
  const c = own(e), group = groupOf(c), a = deepActive();
  const stops = document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,summary,iframe,[tabindex],[contenteditable]').length;
  return { here: here(c), beside: !here(c) && !!group && group.length > 1 && group.includes(c) && !!a && group.some(x => x === a || x.contains(a)),
    size: group ? group.length : 0, stops }; }"""
_KIND = "e => {" + _OWN + r"""
  const c = own(e), role = c.getAttribute('role') || '', t = c.tagName;
  const type = t === 'INPUT' ? c.type : '';
  return { tag: t, type, checked: 'checked' in c ? !!c.checked : c.getAttribute('aria-checked') === 'true',
    native: /^(A|BUTTON|INPUT|SELECT|TEXTAREA|SUMMARY)$/.test(t),
    toggles: /^(checkbox|radio)$/.test(type) || /^(checkbox|switch|radio)$/.test(role),
    text: t === 'TEXTAREA' || c.isContentEditable || (t === 'INPUT' && !/^(checkbox|radio|submit|button|reset|image|file|color|range)$/.test(type)) }; }"""
_OPTIONS = r"""e => { const usable = [...e.options].filter(o => !o.disabled && !(o.parentElement.disabled));
  return { multiple: e.multiple, now: usable.indexOf(e.options[e.selectedIndex]), all: usable.map(o => [o.value, o.label.trim()]) }; }"""


class Keyboard:
    def __init__(self, s: BrowserSession):
        self.s = s

    def _press(self, key: str) -> None:
        self.s.page.keyboard.press(key)
        self.s.page.wait_for_timeout(30)

    def reach(self, target: Locator, what: str) -> None:
        state = target.evaluate(_STATE)
        limit, tried = min(state["stops"] + 15, MAX_PRESSES), False
        for _ in range(limit):
            self.s.ctx.check_cancelled()
            if state["here"]:
                return
            if state["beside"] and not tried:  # only one member of such a group takes Tab
                tried = True
                if self._arrows(target, state["size"]):
                    return
            self._press("Tab")
            state = target.evaluate(_STATE)
        if state["here"]:
            return
        why = " WebKit leaves links out of the Tab order, so try another browser." if self.s.browser_name == "webkit" else ""
        raise TestDefect(f"{what} cannot be reached with the keyboard: Tab was pressed {limit} times.{why}")

    def _arrows(self, target: Locator, size: int) -> bool:
        for key in ("ArrowDown", "ArrowRight"):
            for _ in range(min(size, 60)):
                self._press(key)
                state = target.evaluate(_STATE)
                if state["here"]:
                    return True
                if not state["beside"]:
                    return False
        return False

    def activate(self, target: Locator, what: str, count: int = 1) -> None:
        self.reach(target, what)
        kind = target.evaluate(_KIND)
        if kind["text"] or kind["tag"] == "SELECT":
            return  # clicking a field only puts the cursor there
        if kind["type"] == "radio":
            if not kind["checked"]:  # the arrow keys may have chosen it already
                self._press("Space")
            return
        page, url = self.s.page, self.s.page.url
        before = self.s.mark()
        for _ in range(count):
            if page.is_closed() or page.url != url:
                return
            page.keyboard.press("Space" if kind["toggles"] else "Enter")
            if count > 1:
                page.wait_for_timeout(40)
        # A control built from other elements may listen to Space only.
        if not kind["native"] and not kind["toggles"] and count == 1 and not self.s.changed_since(before, wait=0.6):
            page.keyboard.press("Space")

    def fill(self, target: Locator, value: str, what: str) -> None:
        self.reach(target, what)
        kind = target.evaluate(_KIND)
        if kind["type"] in _DIRECT:  # what has to be typed here depends on the language of the browser
            target.fill(value)
            return
        if not kind["text"]:
            raise TestDefect(f"{what} is not a text field")
        keys = self.s.page.keyboard
        keys.press("ControlOrMeta+A")
        if not value:
            keys.press("Delete")
        elif len(value) > 200 or ("\n" in value and kind["tag"] != "TEXTAREA"):
            keys.insert_text(value)  # as from the clipboard; a typed line break would send the form
        else:
            keys.type(value)

    def select(self, target: Locator, value: str, what: str) -> None:
        self.reach(target, what)
        if target.evaluate(_KIND)["tag"] != "SELECT":
            raise TestDefect(f"{what} is not a selection list")
        options: dict[str, Any] = target.evaluate(_OPTIONS)
        wanted = next((i for part in (0, 1) for i, o in enumerate(options["all"]) if o[part] == value), None)
        if wanted is None:
            raise TestDefect(f"{what} has no option {value!r}")
        if options["multiple"]:
            raise TestDefect(f"{what} takes several options. That is not tried with the keyboard")
        for _ in range(abs(wanted - options["now"])):
            self._press("ArrowDown" if wanted > options["now"] else "ArrowUp")
        try:
            chosen = target.input_value(timeout=2000)
        except PlaywrightError as e:
            if is_crash(e):
                raise
            return  # the choice opened another page
        if chosen != options["all"][wanted][0]:
            raise TestDefect(f"{what} did not take the option {value!r} from the arrow keys")

    def set_checked(self, target: Locator, checked: bool, what: str) -> None:
        self.reach(target, what)
        kind = target.evaluate(_KIND)
        if not kind["toggles"]:
            raise TestDefect(f"{what} is not a checkbox or a radio button")
        if kind["checked"] == checked:
            return
        self._press("Space")
        if target.evaluate(_KIND)["checked"] != checked:
            raise TestDefect(f"{what} did not react to the space bar")
