"""One bounded model call per round. The model proposes ideas in the vocabulary it is given: page and control ids, a fixed
list of actions and checks. What it proposes never counts as evidence, and every check stays `heuristic`."""

from typing import Any, Literal

from omniqa_contracts.quality import Persona
from omniqa_contracts.scenario import ScenarioSpec
from pydantic import Field
from sqlalchemy.orm import Session

from ...agents.contracts import _DATA_RULE, AgentContract, Out, ProposedScenario
from ...db import models as m
from ..scenarios.generators import Facts
from ..scenarios.proposals import Inventory
from .techniques import PREFIX, Idea

MAX_IDEAS = 6


class ProposedIdea(Out):
    expectation: str = Field(max_length=300, description="What a correct application does, in one sentence")
    doubt: str = Field(max_length=300, description="What may be wrong instead, in one sentence")
    reason: str = Field(max_length=500, description="Which of the given facts makes this worth trying")
    technique: Literal["state_transition", "unusual_order", "interruption", "repetition", "combination", "boundary",
                       "permission", "invalid_operation", "consistency", "business_rule"]
    persona: Literal["none", "first_time", "impatient", "error_prone", "mobile", "low_bandwidth", "keyboard"]
    answers: str = Field(max_length=60, description="Id of the person's idea that this tests, else empty")
    rules: list[str] = Field(max_length=5, description="Ids of the given rules that this tests, else empty")
    scenario: ProposedScenario


class MissionIdeas(Out):
    ideas: list[ProposedIdea] = Field(max_length=MAX_IDEAS)


MISSION = AgentContract(
    "mission", MissionIdeas, "reasoning",
    "You are a senior tester who explores a web application with an objective. Propose a few ideas that are likely to show a "
    "real defect and that nobody has tried: look at what was tried and what happened. Something suspicious deserves a closer "
    "look from another side; a path that was blocked needs another way in. First write a test for each idea in people_ideas. "
    "Use only the page, control and rule ids you are given. Put {{unique}} in text you create so that the scenario can find "
    "it again. Write checks that a correct application passes, and at least one check that fails if the doubt is true. "
    "Return no ideas when you have nothing useful to add. " + _DATA_RULE,
    ("objective", "people_ideas", "tried", "rules", "pages", "roles", "features"), 100_000, 16_000, 240, 2, "runs:execute",
)


def propose(db: Session, run: m.TestRun, facts: Facts, *, objective: str, people: list[m.MissionHypothesis], tried: list[dict[str, Any]],
            rules: list[m.BusinessRule]) -> list[Idea]:
    from ...agents import runner

    if not runner.available() or not facts.pages:
        return []
    inventory = Inventory(facts)
    known = {f"r{n + 1}": r for n, r in enumerate(rules[:80])}
    asked = {f"i{n + 1}": h for n, h in enumerate(people[:10])}
    context = {**inventory.context, "objective": objective[:2000], "tried": tried[-120:],
               "people_ideas": [{"id": k, "text": h.text[:500]} for k, h in asked.items()],
               "rules": [{"id": k, "statement": r.statement[:300]} for k, r in known.items()]}
    # Redaction can only make the text shorter or a little longer, hence the margin.
    while context["pages"] and len(str(context)) > MISSION.max_input_chars * 0.8:
        context["pages"].pop()
    reply = runner.run_agent(db, MISSION, context, organization_id=run.organization_id, project_id=run.project_id, run_id=run.id)
    out = []
    for x in reply.ideas if reply else []:
        spec = inventory.build(x.scenario)
        if spec is None:
            continue
        spec = _as_idea(spec, x, [known[r].key for r in x.rules if r in known])
        out.append(Idea("goal", x.technique, f"idea.{spec.key.removeprefix(PREFIX)}"[:400], x.expectation, x.doubt, x.reason,
                        (spec.feature_key or "",), spec, {"critical": 1.0, "high": 0.8, "medium": 0.6}.get(spec.risk, 0.4), spec.persona,
                        author="llm", answers=asked[x.answers].id if x.answers in asked else None))
    return out


def _as_idea(spec: ScenarioSpec, x: ProposedIdea, rule_keys: list[str]) -> ScenarioSpec:
    steps = [s.model_copy(update={"assertions": [a.model_copy(update={"oracle": "heuristic"}) for a in s.assertions]}) for s in spec.steps]
    return spec.model_copy(update={
        "key": f"{PREFIX}{spec.key}"[:300], "steps": steps, "hypothesis": x.doubt, "technique": x.technique, "rule_keys": rule_keys,
        "persona": None if x.persona == "none" else Persona(x.persona).value})
