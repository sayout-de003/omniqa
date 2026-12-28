"""Turns the page source of UiAutomator2 or XCUITest into controls of the form the desktop driver also reports."""

import re
import xml.etree.ElementTree as ET
from typing import Any

from omniqa_contracts.scenario import Target

from ..desktop.driver import DriverError
from ..desktop.handler import find

MAX_CONTROLS = 5000
MAX_SOURCE = 20_000_000
# Questions of the system about the app under test. Nothing else outside the app is read or touched.
PERMISSION_APPS = {"com.android.permissioncontroller", "com.google.android.permissioncontroller",
                   "com.android.packageinstaller", "com.google.android.packageinstaller"}
SPRINGBOARD = "com.apple.springboard"
_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
_ANDROID = {"Button": "button", "ImageButton": "button", "FloatingActionButton": "button", "EditText": "textbox",
            "AutoCompleteTextView": "textbox", "MultiAutoCompleteTextView": "textbox", "CheckBox": "checkbox",
            "Switch": "switch", "SwitchCompat": "switch", "ToggleButton": "switch", "RadioButton": "radio",
            "TextView": "text", "CheckedTextView": "option", "ImageView": "img", "Spinner": "combobox",
            "SeekBar": "slider", "ProgressBar": "progressbar", "WebView": "document", "RecyclerView": "list",
            "ListView": "list", "ScrollView": "group", "Image": "img"}
_IOS = {"Button": "button", "TextField": "textbox", "SecureTextField": "textbox", "SearchField": "searchbox",
        "TextView": "textbox", "Switch": "switch", "Toggle": "switch", "CheckBox": "checkbox", "RadioButton": "radio",
        "StaticText": "text", "Image": "img", "Link": "link", "Cell": "listitem", "Slider": "slider", "Stepper": "spinbutton",
        "Picker": "combobox", "PickerWheel": "combobox", "Tab": "tab", "NavigationBar": "banner", "Alert": "dialog",
        "Sheet": "dialog", "ProgressIndicator": "progressbar", "Table": "list", "CollectionView": "list",
        "WebView": "document", "MenuItem": "menuitem", "SegmentedControl": "tablist", "Icon": "button", "Key": "button"}
_IOS_TAPPED = {"button", "link", "listitem", "tab", "menuitem", "switch", "checkbox", "radio"}
_TYPED = {"textbox", "searchbox"}


def _parse(source: str) -> ET.Element:
    # Neither driver writes a document type. With one, an app's text could make the parser expand entities.
    if len(source) > MAX_SOURCE or "<!DOCTYPE" in source or "<!ENTITY" in source:
        raise DriverError("helper_failed", "The screen could not be read safely.")
    try:
        return ET.fromstring(source.encode())  # noqa: S314 - see above
    except ET.ParseError:
        raise DriverError("helper_failed", "The screen could not be read.") from None


def read_android(source: str, allowed: set[str]) -> dict[str, Any]:
    controls: list[dict] = []
    seen = allowed | PERMISSION_APPS

    def walk(node: ET.Element, borrower: int | None) -> None:
        a = node.attrib
        box = _BOUNDS.fullmatch(a.get("bounds", ""))
        if box and a.get("package") in seen and a.get("displayed", "true") == "true" and len(controls) <= MAX_CONTROLS:
            x, y, right, bottom = map(int, box.groups())
            role = _ANDROID.get(re.split(r"[.$]", a.get("class", node.tag))[-1], "group")
            secure, tapped = a.get("password") == "true", a.get("clickable") == "true"
            text, label, hint = a.get("text", ""), a.get("content-desc", ""), a.get("hint", "")
            if role in _TYPED:
                name, value = label or hint, "" if secure or text == hint else text
                placeholder = hint or text if not secure else hint
            else:
                name, value, placeholder = text or label, label if text else "", ""
            if tapped and role in ("group", "text", "img", "listitem"):
                role = "button"
            borrows = tapped and not name and role == "button"
            if borrows:  # Compose and list rows: the text is in a child
                name = " ".join(t for n in node.iter() if n is not node
                                and (t := n.get("text") or n.get("content-desc"))
                                and n.get("clickable") != "true" and n.get("password") != "true")[:300]
            controls.append({
                "id": len(controls), "role": role, "name": name, "value": value, "placeholder": placeholder,
                "test_id": a.get("resource-id", "").rsplit(":id/", 1)[-1], "enabled": a.get("enabled") == "true",
                "checked": a.get("checked") == "true" if a.get("checkable") == "true" else None,
                "focused": a.get("focused") == "true", "secure": secure, "tapped": tapped,
                "scrolls": a.get("scrollable") == "true", "selected": a.get("selected") == "true", "bounds": (x, y, right - x, bottom - y), "inside": borrower,
                "xpath": f'//{node.tag}[@bounds="{a["bounds"]}"]'})
            if tapped:
                borrower = controls[-1]["id"] if borrows else None
        for child in node:
            walk(child, borrower)

    walk(_parse(source), None)
    return _snapshot(controls)


def read_ios(source: str, front: str, allowed: set[str]) -> dict[str, Any]:
    root = _parse(source)
    if front in allowed:
        roots = [root]
    elif front == SPRINGBOARD:  # only a question of the system, never the home screen
        roots = [n for n in root.iter() if n.tag == "XCUIElementTypeAlert"]
    else:
        roots = []
    controls: list[dict] = []

    def walk(node: ET.Element, borrower: int | None) -> None:
        a = node.attrib
        role = _IOS.get(node.tag.removeprefix("XCUIElementType"), "group")
        if a.get("visible", "true") == "true" and "width" in a and node.tag != "XCUIElementTypeApplication" \
                and len(controls) <= MAX_CONTROLS:
            x, y, w, h = (int(float(a.get(k) or 0)) for k in ("x", "y", "width", "height"))
            secure = node.tag == "XCUIElementTypeSecureTextField"
            tapped = role in _IOS_TAPPED
            label, raw, hint = a.get("label", ""), a.get("value", ""), a.get("placeholderValue", "")
            on = {"1": True, "0": False}.get(raw) if role in ("switch", "checkbox", "radio") else None
            value = "" if secure or on is not None or raw in (hint, label) else raw
            controls.append({
                "id": len(controls), "role": role, "name": label or (hint if role in _TYPED else ""), "value": value,
                "placeholder": hint, "test_id": a.get("name", "") if a.get("name") != label else "", "enabled": a.get("enabled") == "true", "checked": on,
                "focused": False, "secure": secure, "tapped": tapped, "scrolls": role == "list", "selected": raw == "1" and role in ("button", "tab"),
                "bounds": (x, y, w, h), "inside": borrower, "xpath": f"//{node.tag}[" + " and ".join(
                    f'@{k}="{a.get(k, "0")}"' for k in ("x", "y", "width", "height")) + "]"})
            if tapped:
                borrower = controls[-1]["id"]
        for child in node:
            walk(child, borrower)

    for r in roots:
        walk(r, None)
    return _snapshot(controls)


def _snapshot(controls: list[dict]) -> dict[str, Any]:
    truncated = len(controls) > MAX_CONTROLS
    return {"controls": controls[:MAX_CONTROLS], "truncated": truncated}


def matches(controls: list[dict], target: Target) -> list[dict]:
    """Like the desktop's `find`, but the text inside a button is the button, not a second match."""
    if target.test_id:
        target = target.model_copy(update={"test_id": target.test_id.rsplit(":id/", 1)[-1]})
    found = find(controls, target)
    ids = {c["id"] for c in found}
    return [c for c in found if c["inside"] not in ids]


def shape(controls: list[dict]) -> list[tuple]:
    """What makes a screen the same screen when its contents change."""
    return sorted({(c["role"], c["test_id"] or (c["name"] if c["tapped"] else "")) for c in controls
                   if c["tapped"] or c["role"] in _TYPED or c["test_id"]})


def heading(controls: list[dict]) -> str:
    bar = next((c for c in controls if c["role"] == "banner" and c["name"]), None)
    texts = sorted((c for c in controls if c["role"] == "text" and c["name"].strip() and c["inside"] is None),
                   key=lambda c: (c["bounds"][1], c["bounds"][0]))
    chosen = bar or (texts[0] if texts else None)
    return " ".join(chosen["name"].split())[:120] if chosen else ""
