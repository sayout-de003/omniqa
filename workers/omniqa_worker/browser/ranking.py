"""Which action exploration tries next. Pure functions, so that the order can be explained and tested.

Every candidate gets named factors that add up to its score; the highest score runs first. The factors follow the
product's list: importance, business risk and defect history, novelty, unexplored state, execution cost. Destructive
actions are not ranked: policy leaves them out before.
"""

import re
from dataclasses import dataclass, field

MODES = ("autonomous", "guided", "targeted", "risk", "regression", "post_deploy")
IMPORTANT = re.compile(r"check|cart|order|account|profile|admin|user|setting|billing|create|new|add|edit|manage|report|"
                       r"search|upload|import|export", re.I)
_BASE = {"goto": 8.0, "submit": 7.0, "click": 6.0}
# How strongly a route's risk or defect history counts. In a risk run it outweighs everything else together.
_HISTORY = {"risk": 30.0, "regression": 30.0, "post_deploy": 20.0}
_NEW_ROUTE = 15.0


@dataclass(frozen=True)
class Candidate:
    kind: str  # goto | click | submit
    route: str  # where it leads; for clicks and forms, the page they are on
    name: str = ""
    depth: int = 0
    in_dialog: bool = False
    in_nav: bool = False
    writes_records: bool = False  # a create or edit form
    siblings: int = 0  # similar addresses that were opened or are waiting
    has_query: bool = False
    route_seen: bool = False


@dataclass(frozen=True)
class Plan:
    """The choice of the run, in the form exploration needs."""

    mode: str = "autonomous"
    focus_routes: tuple[str, ...] = ()
    priority_routes: dict[str, float] = field(default_factory=dict)
    known_routes: frozenset[str] = frozenset()

    def expands(self, route: str) -> bool:
        """Whether the controls of a page on this route are used. Guided: only on the given pages, so that the run
        covers them and what they link to. Targeted: only on pages of the chosen features."""
        if self.mode == "guided":
            return route in self.focus_routes
        if self.mode == "targeted":
            return any(under(route, f) for f in self.focus_routes)
        return True

    def opens(self, route: str) -> bool:
        """Whether a link to this route is followed at all."""
        return self.mode != "targeted" or self.expands(route)

    def weight(self, route: str) -> float:
        """0..1. A page takes the weight of the nearest known parent, so /orders/{id}/edit inherits from /orders."""
        parts = route.rstrip("/").split("/")
        for n in range(len(parts), 1, -1):
            if (w := self.priority_routes.get("/".join(parts[:n]))) is not None:
                return min(max(w, 0.0), 1.0)
        return min(max(self.priority_routes.get("/", 0.0), 0.0), 1.0) if route == "/" else 0.0


def under(route: str, prefix: str) -> bool:
    prefix = prefix.rstrip("/")
    return route.rstrip("/") == prefix or (bool(prefix) and route.startswith(prefix + "/"))


def factors(c: Candidate, plan: Plan) -> dict[str, float]:
    out = {
        "base": _BASE[c.kind],
        "importance": (2.0 if IMPORTANT.search(c.name) else 0.0) + (3.0 if c.writes_records else 0.0),
        "place": (3.0 if c.in_dialog else 0.0) + (2.0 if c.in_nav else 0.0),
        "history": _HISTORY.get(plan.mode, 0.0) * plan.weight(c.route),
        "new_route": _NEW_ROUTE if plan.mode == "post_deploy" and plan.known_routes and c.route not in plan.known_routes else 0.0,
        "repetition": -float(min(c.siblings, 8)) - (4.0 if c.has_query else 0.0) - (5.0 if c.route_seen else 0.0),
        "cost": -1.5 * c.depth,
    }
    return {k: v for k, v in out.items() if v}


def score(c: Candidate, plan: Plan) -> float:
    return sum(factors(c, plan).values())
