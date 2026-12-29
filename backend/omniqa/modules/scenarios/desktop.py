"""Scenarios for the windows that `desktop.discover` found. Everything starts with a fresh launch of the app."""

from omniqa_contracts.discovery import DiscoveryBundle, PageState
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.enums import TestCategory as T
from omniqa_contracts.scenario import Assertion, LaunchApp, ScenarioSpec, Step, Target, WaitFor

from ..knowledge_graph.paths import area
from ..mobile.scenarios import PREFIX, _landmark, _name, _paths, _reaction, _typed, alive
from .build import click, slug, spec

LIMIT = 80


def generate(bundle: DiscoveryBundle) -> list[ScenarioSpec]:
    app = bundle.base_url.removeprefix(PREFIX)
    out: dict[str, ScenarioSpec] = {}

    def add(key: str, title: str, category: T, steps: list[Step], route: str, *, raw_key: bool = False, **kw) -> None:
        key = key if raw_key else f"desktop.{slug(app)}.{key}"
        if key not in out and len(out) < LIMIT:
            out[key] = spec(key, title, category, steps, adapter="desktop", feature_key=area(route)[0],
                            evidence_requirements=[EvidenceType.SCREENSHOT], **kw)

    def launch(*asserts: Assertion) -> Step:
        return Step(title="Start the app", do=LaunchApp(app=app), assertions=[alive(), *asserts])

    def go(path: list[Target]) -> list[Step]:
        return [launch(), *(click(t, f"Click {_name(t)}") for t in path)]

    for o in bundle.observations:
        if o.kind == "app_crash" and o.data.get("known_path"):
            path = [Target.model_validate(t) for t in o.data.get("path", [])]
            add(f"obs.{o.key}", o.title.replace("The app crashes", "The app does not crash"), T.RELIABILITY,
                [*go(path), Step(title="Wait", do=WaitFor(milliseconds=1000), assertions=[alive()])],
                o.page_url.removeprefix(bundle.base_url) or "/", raw_key=True, priority=1, risk=S.HIGH, mutates_state=bool(path))
    if not bundle.pages:
        return list(out.values())

    first, pages, paths = bundle.pages[0], {p.key: p for p in bundle.pages}, _paths(bundle)
    mark = _landmark(first)
    add("launch", "The app starts", T.FUNCTIONAL, [launch(*([mark] if mark else []))], "/", priority=1, risk=S.HIGH)
    crashing = [o.target for o in bundle.observations if o.target]
    for key, path in paths.items():
        page: PageState = pages[key]
        where = page.title or page.route
        fill, kept = _typed(page)
        if fill:
            # Typing stays in the window: nothing here presses a button that saves.
            add(f"type.{slug(key)}", f"{where} takes text", T.FUNCTIONAL,
                [*go(path), *fill, Step(title="Wait", do=WaitFor(milliseconds=500), assertions=[alive(), *([kept] if kept else [])])],
                page.route, priority=2, mutates_state=True)
        for c in page.controls:
            if c.disabled or c.destructive_hint or c.target in crashing or not c.explored:
                continue
            goal = next((pages.get(t.to_key) for t in bundle.transitions if t.from_key == key and t.target == c.target), None)
            name = c.name or c.target.test_id or "a control"
            title = f"{name} opens {goal.title or goal.route}" if goal else f"{name} on {where} reacts"
            # From outside, nobody can tell whether a click changes data.
            add(f"click.{slug(key)}.{slug(name)}", title, T.FUNCTIONAL,
                [*go(path), click(c.target, f"Click {name}", *_reaction(page, goal))], page.route, priority=3, mutates_state=True)
    return list(out.values())
