"""Turns model proposals into scenarios. The model names controls by id from the inventory it was given, so it cannot
invent a locator, a URL or an action, and every check it writes is a `heuristic` oracle."""

from typing import Any

from omniqa_contracts.discovery import ControlInfo, PageState
from omniqa_contracts.enums import Severity as S
from omniqa_contracts.scenario import (
    Click,
    Fill,
    GoBack,
    Navigate,
    Reload,
    ScenarioSpec,
    Select,
    SetChecked,
    Step,
)
from pydantic import ValidationError

from ...agents.contracts import ProposedScenario, ScenarioProposals
from ..knowledge_graph.paths import area
from .build import check, login, no_5xx, slug, spec
from .generators import GUEST, Facts


class Inventory:
    def __init__(self, facts: Facts, max_pages: int = 40, max_controls: int = 40):
        self.pages: dict[str, PageState] = {}
        self.controls: dict[str, tuple[ControlInfo, PageState]] = {}
        listing: list[dict[str, Any]] = []
        for p in facts.pages[:max_pages]:
            pid = f"p{len(self.pages) + 1}"
            self.pages[pid] = p
            fields = [c for form in p.forms for c in [*form.fields, *([form.submit] if form.submit else [])]]
            shown = []
            for c in [*fields, *(c for c in p.controls if c not in fields)][:max_controls]:
                cid = f"c{len(self.controls) + 1}"
                self.controls[cid] = (c, p)
                shown.append({"id": cid, "kind": c.kind, "name": c.name, "required": c.required, "options": c.options[:15]})
            listing.append({"id": pid, "route": p.route, "title": p.title, "roles": p.roles, "controls": shown})
        self.context = {
            "pages": listing, "roles": [GUEST, *facts.roles],
            "features": sorted({area(p.route)[1] for p in facts.pages}),
        }
        self.roles = set(self.context["roles"])

    def build(self, x: ProposedScenario) -> ScenarioSpec | None:
        """None when the proposal refers to something that does not exist."""
        if x.role not in self.roles or any(not 0 <= c.after_step < len(x.steps) for c in x.checks):
            return None
        role = None if x.role == GUEST else x.role
        steps, home, deletes = [login(role)], None, x.deletes_data
        try:
            for i, s in enumerate(x.steps):
                asserts = []
                for c in x.checks:
                    if c.after_step != i:
                        continue
                    target = self.controls[c.ref][0].target if c.kind in ("control_visible", "field_invalid") else None
                    if c.kind in ("text_visible", "text_absent") and not c.value.strip():
                        return None
                    asserts.append(no_5xx() if c.kind == "no_server_error" else check(
                        "element_visible" if c.kind == "control_visible" else c.kind, f"{x.title}: {c.kind.replace('_', ' ')}",
                        severity=x.risk, target=target, value=c.value if c.kind.startswith("text_") else None))
                if s.action == "open_page":
                    home = home or self.pages[s.ref]
                    do: Any = Navigate(url=self.pages[s.ref].url)
                elif s.action in ("reload", "go_back"):
                    do = Reload() if s.action == "reload" else GoBack()
                else:
                    control = self.controls[s.ref][0]
                    # The model's own flag is not trusted: the control decides.
                    deletes = deletes or control.destructive_hint
                    do = {"click": lambda t: Click(target=t), "fill": lambda t, v=s.value: Fill(target=t, value=v),
                          "select": lambda t, v=s.value: Select(target=t, value=v), "check": lambda t: SetChecked(target=t)}[s.action](control.target)
                steps.append(Step(title=s.title, do=do, assertions=asserts))
            if home is None:
                return None
            acts = any(s.action in ("click", "fill", "select", "check") for s in x.steps)
            return spec(f"llm.{area(home.route)[0]}.{slug(x.slug)}", x.title, x.category, steps, objective=x.objective,
                        feature_key=area(home.route)[0], user_role=role, risk=x.risk, mutates_state=x.changes_data or acts,
                        destructive=deletes, priority=2 if x.risk in (S.CRITICAL, S.HIGH) else 3)
        except (KeyError, ValidationError):
            return None

    def build_all(self, proposals: ScenarioProposals) -> list[ScenarioSpec]:
        return [s for x in proposals.scenarios if (s := self.build(x))]
