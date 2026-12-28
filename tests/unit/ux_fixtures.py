"""Invented screens, described the way the worker describes them."""

from omniqa.modules.ux.screens import Screen
from omniqa_contracts.quality import UxCapture, UxElement

BLUE = {"background": "#1a56db", "surface": "#ffffff", "color": "#ffffff", "font_size": "16"}
PLAIN = {"background": "", "surface": "#ffffff", "color": "#222222", "font_size": "16"}


def el(ref, tag="button", name="", *, at=(20, 100, 120, 40), interactive=True, **kw):
    kw.setdefault("style", dict(PLAIN))
    kw.setdefault("landmark", "main")
    kw.setdefault("group", "main-1")
    kw.setdefault("text", name if tag not in ("input", "select", "textarea") else "")
    return UxElement(ref=ref, tag=tag, name=name, box=at, interactive=interactive, **kw)


def loud(ref, name, **kw):
    return el(ref, name=name, **{"style": dict(BLUE)} | kw)


def link(ref, name, href, **kw):
    return el(ref, "a", name, href=href, **kw)


def nav(ref, name, href, **kw):
    return link(ref, name, href, **{"landmark": "navigation", "group": "nav-1"} | kw)


def text(ref, words, **kw):
    return el(ref, "p", interactive=False, text=words, **kw)


def field(ref, label, **kw):
    kw.setdefault("input_type", "text")
    return el(ref, "input", kw.pop("name", label), label=label, **{"form": "f1", "group": "form-1", "at": (20, 200, 300, 40)} | kw)


def submit(ref, name="Save", **kw):
    return loud(ref, name, **{"form": "f1", "group": "form-1", "input_type": "submit"} | kw)


def screen(route, *elements, phone=False, role="guest", **kw):
    kw.setdefault("title", f"Page {route}")
    kw.setdefault("headings", [(1, f"Heading of {route}")])
    kw.setdefault("text_excerpt", "Some text")
    kw.setdefault("screenshot_evidence_id", f"shot:{route}")
    c = UxCapture(url=f"https://shop.example.com{route}", route=route, role=role, viewport=(390, 844) if phone else (1280, 800), elements=list(elements), **kw)
    return Screen(c, f"capture:{route}")
