"""logic.stateful: model-based testing of an API.

Hypothesis is not used. It decides from repeated plays whether an example is flaky, expects each play to start from the same
state, and shrinks without a limit on requests. This application is live, cannot be reset, and may have a race that shows only
sometimes; and every request counts against the budget of the job. The generator and the shrinker here know that."""

import time
from typing import Any

from omniqa_contracts.enums import Autonomy, EvidenceType
from omniqa_contracts.outside import moves_money, removes_data, sends_message
from omniqa_contracts.quality import ApiAction, StatefulInput, StatefulResult, Violation

from ..errors import DeadlineExceeded, EnvironmentFailure, PolicyBlocked
from .engine import SIGN_IN_TRIES, Breach, Engine, Trace
from .plan import Plan, Planner, simpler
from .replay import Builder

MAX_VIOLATIONS = 10
MAX_PLAYS = 60  # to shorten one violating sequence
RACE_TRIES = 3


class Campaign:
    def __init__(self, ctx: Any, task: StatefulInput):
        self.ctx, self.task, self.policy = ctx, task, ctx.policy
        self.result = StatefulResult(seed=task.seed)
        self.engine = Engine(ctx, task, self.result)
        self.started = time.monotonic()
        self.failures = 0

    def spent(self, share: float) -> bool:
        """Whether this share of the time or of the request budget is used. The rest is for finishing properly."""
        elapsed = time.monotonic() - self.started
        whole = elapsed + max(self.ctx.remaining_seconds(), 0)
        return elapsed >= whole * share or self.ctx.proxy.count >= self.policy.network.max_requests * share

    def play(self, plan: Plan, ignore: set[str] = frozenset(), only: str | None = None) -> Trace:
        try:
            trace = self.engine.play(plan, ignore, only)
        except EnvironmentFailure:
            self.failures += 1
            if self.failures >= 3 or any(n >= SIGN_IN_TRIES for n in self.engine.refused.values()):
                raise
            return Trace()
        self.failures = 0
        return trace

    def run(self) -> StatefulResult:
        planner, found = Planner(self.task), set()
        for a in self.task.actions:
            self.result.actions_succeeded.setdefault(a.name, 0)
        if not planner.actions:
            self.result.notes.append("No action could be reached: the records that they need cannot be created.")
            return self.result
        for i in range(self.task.max_examples):
            if self.spent(0.7):
                self.result.notes.append(f"Stopped after {i} of {self.task.max_examples} sequences: the time or the requests of the job were used up.")
                break
            plan = planner.sequence(i)
            try:
                for breach in self.play(plan, ignore=found).breaches:
                    found.add(breach.identity)
                    self._report(plan, breach)
            except DeadlineExceeded:  # slow answers used up the reserve. What was found before is still worth reporting
                self.result.notes.append(f"Stopped during sequence {i + 1} of {self.task.max_examples}: the time of the job was used up.")
                break
            if len(self.result.violations) >= MAX_VIOLATIONS:
                self.result.notes.append(f"Stopped after {MAX_VIOLATIONS} different violations.")
                break
        never = [name for name, n in self.result.actions_succeeded.items() if not n]
        if never:
            self.result.notes.append(f"Never succeeded, so not tested: {', '.join(never)[:1500]}")
        return self.result

    def _again(self, plan: Plan, identity: str) -> tuple[Breach, Trace] | None:
        """Whether the plan still shows the breach. A race may need more than one try."""
        for _ in range(RACE_TRIES if any(c.twice == "together" for c in plan) else 1):
            trace = self.play(plan, only=identity)
            if trace.breaches:
                return trace.breaches[0], trace
        return None

    def _report(self, plan: Plan, breach: Breach) -> None:
        plan = [c for c in plan if c.uid <= breach.uid]
        shown = self._again(plan, breach.identity)
        if shown is None:
            self.result.notes.append(f"Seen once and not again, so not reported: {breach.message}")
            return
        plan, plays, improved = [c for c in plan if c.uid <= shown[0].uid], 1, True
        while improved and plays < MAX_PLAYS and not self.spent(0.9):
            improved = False
            for smaller in simpler(plan):
                plays += 1
                if again := self._again(smaller, breach.identity):
                    shown, improved = again, True
                    plan = [c for c in smaller if c.uid <= again[0].uid]
                    break
                if plays >= MAX_PLAYS or self.spent(0.9):
                    break
        final, trace = shown
        self.ctx.upload_json(EvidenceType.API_EXCHANGE, {"violation": final.message, "exchanges": trace.exchanges[-60:]}, f"Sequence: {final.message}"[:200])
        scenario = Builder(self.task, plan, final, trace, self.policy.allow_destructive).build()
        self.result.violations.append(Violation(rule_key=final.rule_key, message=final.message, scenario=scenario))
        self.ctx.event("logic.violation", final.message, rule=final.rule_key, steps=len(plan))


def allowed(actions: list[ApiAction], may_delete: bool) -> tuple[list[ApiAction], list[str]]:
    """The planner of the control plane left these out already. The worker does not rely on that."""
    kept, notes = [], []
    for a in actions:
        reason = ("may send a message to someone" if sends_message(a.method, a.path) else "may move money" if moves_money(a.method, a.path)
                  else "deletes data, which this environment does not allow" if removes_data(a.method, a.path) and not may_delete else "")
        kept += [] if reason else [a]
        notes += [f"Not tested: {a.name}, because it {reason}."] if reason else []
    return kept, notes


def run(ctx: Any) -> dict:
    task, policy = ctx.input, ctx.policy
    if policy.autonomy == Autonomy.OBSERVE:
        raise PolicyBlocked("The project is in Observe mode, and generated sequences change data")
    if policy.is_production:
        raise PolicyBlocked("Generated sequences never run against a production environment")
    actions, notes = allowed(task.actions, policy.allow_destructive)
    if not any(a.method != "GET" for a in actions):
        raise PolicyBlocked("No action is left that this environment allows")
    task = task.model_copy(update={"actions": actions})
    campaign = Campaign(ctx, task)
    problems: dict[str, str] = {}
    for role in sorted({a.role for a in actions if a.role}):
        try:
            campaign.engine.login.auth(role)
        except EnvironmentFailure as e:
            problems[role] = str(e)
    if problems:
        task.actions = [a for a in actions if a.role not in problems]
        if not any(a.method != "GET" for a in task.actions):
            raise EnvironmentFailure(next(iter(problems.values())))
        notes += [f"Not tested as {role}: {why}" for role, why in problems.items()]
        campaign = Campaign(ctx, task)
    campaign.result.notes += notes
    ctx.event("logic.started", f"Up to {task.max_examples} sequences over {len(task.actions)} actions, seed {task.seed}")
    result = campaign.run()
    ctx.event("logic.finished", f"{result.sequences} sequences, {result.requests} requests, {len(result.violations)} violations")
    return result.model_dump(mode="json")
