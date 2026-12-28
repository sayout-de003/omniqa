"""Scenarios for the screens that `mobile.discover` found. Everything starts with a fresh launch of the app."""

from collections import deque

from omniqa_contracts.discovery import ControlInfo, DiscoveryBundle, PageState
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.scenario import (
    Assertion,
    DeviceControl,
    Extract,
    Fill,
    LaunchApp,
    ScenarioSpec,
    Step,
    Target,
    WaitFor,
)

from ..knowledge_graph.paths import area
from ..scenarios.build import UNIQUE, check, click, slug, spec

LIMIT = 100
SCREENS = 6  # rotated and sent to the background; the rest are only opened
PREFIX = "app://"  # base_url of a mobile discovery


def alive() -> Assertion:
    return check("app_running", "The app keeps running", "universal", S.HIGH)


def _name(t: Target) -> str:
    return t.description or t.name or t.test_id or "the control"


def _device(do: str, title: str, *asserts: Assertion) -> Step:
    return Step(title=title, do=DeviceControl(do=do), assertions=list(asserts))


def _paths(bundle: DiscoveryBundle) -> dict[str, list[Target]]:
    """The shortest way from the first screen to every other one."""
    paths: dict[str, list[Target]] = {bundle.pages[0].key: []}
    queue = deque(paths)
    while queue:
        here = queue.popleft()
        for t in bundle.transitions:
            if t.from_key == here and t.to_key not in paths and t.target:
                paths[t.to_key] = [*paths[here], t.target]
                queue.append(t.to_key)
    return paths


class _Maker:
    def __init__(self, bundle: DiscoveryBundle, platform: str):
        self.bundle, self.platform, self.app_id = bundle, platform, bundle.base_url.removeprefix(PREFIX)
        self.out: dict[str, ScenarioSpec] = {}

    def add(self, key: str, title: str, category: T, steps: list[Step], route: str, *, raw_key: bool = False, **kw) -> None:
        key = key if raw_key else f"mobile.{self.platform}.{self.app_id}.{key}"
        if key not in self.out and len(self.out) < LIMIT:
            self.out[key] = spec(key, title, category, steps, adapter=self.platform, feature_key=area(route)[0],
                                 evidence_requirements=[EvidenceType.SCREENSHOT, EvidenceType.DEVICE_LOG], **kw)

    def launch(self, *asserts: Assertion) -> Step:
        return Step(title="Start the app", do=LaunchApp(app=self.app_id), assertions=[alive(), *asserts])

    def go(self, path: list[Target]) -> list[Step]:
        return [self.launch(), *(click(t, f"Tap {_name(t)}") for t in path)]


def _landmark(page: PageState) -> Assertion | None:
    c = next((c for c in page.controls if not c.disabled), None)
    return check("element_visible", f"{c.name or 'A control'} is on the screen", target=c.target) if c else None


def _typed(page: PageState) -> tuple[list[Step], Assertion | None]:
    """Fill in the first plain field, and the check that the text is still there later. What the field made of the text
    is read back first, because a field may format it."""
    field = next((c for c in page.controls if c.kind == "input" and c.input_type != "password" and not c.disabled), None)
    if field is None:
        return [], _landmark(page)
    t = field.target
    source = f"test_id={t.test_id}" if t.test_id else f"{t.role}={t.name}"
    return [Step(title=f"Type in {field.name or 'the field'}", do=Fill(target=t, value=f"Omniqa {UNIQUE}")),
            Step(title="Remember what the field shows", do=Extract(var="typed", source="text", expression=source)),
            ], check("text_visible", "What was typed is still there", value="{{vars.typed}}")


def _reaction(page: PageState, target: PageState | None) -> list[Assertion]:
    out = [check("state_changed", "The app reacts"), alive()]
    if target and target.heading and target.heading != page.heading:
        out.append(check("text_visible", f"{target.heading} opens", value=target.heading))
    return out


def generate(bundle: DiscoveryBundle, platform: str) -> list[ScenarioSpec]:
    if not bundle.pages and not bundle.observations:
        return []
    m = _Maker(bundle, platform)
    _crashes(m)
    if not bundle.pages:
        return list(m.out.values())
    first, pages, paths = bundle.pages[0], {p.key: p for p in bundle.pages}, _paths(bundle)
    mark = _landmark(first)
    m.add("launch", "The app starts", T.FUNCTIONAL, [m.launch(*([mark] if mark else []))], "/", priority=1, risk=S.HIGH)
    m.add("restart", "The app starts again after it was stopped", T.RELIABILITY, [
        m.launch(), _device("terminate", "Stop the app"), m.launch(*([mark] if mark else []))], "/", priority=2)

    for key, path in list(paths.items())[:SCREENS]:
        page = pages[key]
        fill, kept = _typed(page)
        kept_checks = [alive(), *([kept] if kept else [])]
        where, ident = page.title or page.route, slug(key)
        m.add(f"rotate.{ident}", f"{where} survives turning the device", T.COMPATIBILITY, [
            *m.go(path), *fill, _device("rotate_landscape", "Turn the device", *kept_checks),
            _device("rotate_portrait", "Turn it back", *kept_checks)], page.route, priority=2)
        m.add(f"background.{ident}", f"{where} survives a switch to another app", T.RELIABILITY, [
            *m.go(path), *fill, _device("background", "Leave the app"),
            Step(title="Wait", do=WaitFor(milliseconds=2000)),
            _device("foreground", "Come back", *kept_checks)], page.route, priority=2)
    if platform == "android":  # the iOS simulator cannot go offline
        tour = next((p for p in paths.values() if p), [])
        m.add("offline", "The app works without a network connection", T.RELIABILITY, [
            m.launch(), _device("network_off", "Switch the network off", alive()),
            *(click(t, f"Tap {_name(t)}", alive()) for t in tour), _device("terminate", "Stop the app"),
            m.launch(check("text_absent", "No raw error is shown", value="Exception"))], "/", priority=2,
              cleanup=[_device("network_on", "Switch the network on")])

    crashing = [o.target for o in bundle.observations if o.target]
    for key, path in paths.items():
        page = pages[key]
        for c in page.controls:
            if c.disabled or c.destructive_hint or c.target in crashing or not (c.explored or c.kind == "checkbox"):
                continue
            goal = next((pages.get(t.to_key) for t in bundle.transitions if t.from_key == key and t.target == c.target), None)
            _tap(m, page, path, c, goal)
    return list(m.out.values())


def _tap(m: _Maker, page: PageState, path: list[Target], c: ControlInfo, goal: PageState | None) -> None:
    name = c.name or c.target.test_id or "a control"
    title = f"{name} opens {goal.title or goal.route}" if goal else f"{name} on {page.title or page.route} reacts"
    # From outside, nobody can tell whether a tap changes data.
    m.add(f"tap.{slug(page.key)}.{slug(name)}", title, T.FUNCTIONAL,
          [*m.go(path), click(c.target, f"Tap {name}", *_reaction(page, goal))], page.route, priority=3, mutates_state=True)


def _crashes(m: _Maker) -> None:
    """The key makes the scenario's result part of the finding that the observation opened."""
    for o in m.bundle.observations:
        if o.kind != "app_crash" or not o.data.get("known_path"):
            continue
        path = [Target.model_validate(t) for t in o.data.get("path", [])]
        steps = m.go(path)
        steps.append(Step(title="Wait", do=WaitFor(milliseconds=1000), assertions=[alive()]))
        m.add(f"obs.{o.key}", o.title.replace("The app crashes", "The app does not crash"), T.RELIABILITY, steps,
              o.page_url.removeprefix(f"{PREFIX}{m.app_id}") or "/", raw_key=True, priority=1, risk=S.HIGH,
              mutates_state=bool(path))
