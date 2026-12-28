"""Whether the focused element shows that it has the focus (WCAG 2.4.7)."""

from playwright.sync_api import Page

from .dom import FOCUS_AWAY, FOCUS_BACK, FOCUS_NOW
from .images import compare_images

Shown = tuple[bool | None, str]  # None = cannot be told


def picture_area(info: dict) -> dict[str, float] | None:
    """The element with a margin for rings and shadows, cut to the visible part of the page."""
    b, (w, h) = info["box"], info["view"]
    left, top = max(b["x"] - 8, 0), max(b["y"] - 8, 0)
    right, bottom = min(b["x"] + b["width"] + 8, w), min(b["y"] + b["height"] + 8, h)
    return {"x": left, "y": top, "width": right - left, "height": bottom - top} if right - left >= 2 and bottom - top >= 2 else None


def focus_shown(page: Page) -> Shown:
    info = page.evaluate(FOCUS_NOW)
    if info is None:
        return False, "no element has the focus"
    if info["frame"]:
        return None, "the focus is inside an embedded frame"
    if not info["visible"]:
        return False, f"{info['say']} has the focus but cannot be seen"
    if info["sign"]:
        return True, f"{info['say']} shows it with {'an outline' if info['sign'] == 'outline' else 'a text cursor'}"
    area = picture_area(info)
    if area is None:
        return False, f"{info['say']} has the focus but cannot be seen"
    page.wait_for_timeout(200)  # a transition to the focused style
    focused = page.screenshot(clip=area, animations="disabled", caret="hide")
    page.evaluate(FOCUS_AWAY)
    page.wait_for_timeout(200)
    plain = page.screenshot(clip=area, animations="disabled", caret="hide")
    page.evaluate(FOCUS_BACK)
    if compare_images(plain, focused)[0] > 0:
        return True, f"{info['say']} looks different with the focus"
    return False, f"{info['say']} looks the same with and without the focus"
