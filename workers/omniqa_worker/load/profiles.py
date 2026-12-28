"""How many users are active at each moment of a load test."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Stage:
    name: str
    share: float  # of the total time
    start: float  # of the peak number of users
    end: float


def hold(name: str, share: float, level: float) -> Stage:
    return Stage(name, share, level, level)


PROFILES: dict[str, tuple[Stage, ...]] = {
    "smoke": (hold("steady", 1, 0),),  # level 0 still means one user
    "baseline": (hold("steady", 1, 0.25),),
    "load": (Stage("ramp up", 0.2, 0, 1), hold("steady", 0.7, 1), Stage("ramp down", 0.1, 1, 0)),
    "stress": (hold("25%", 0.25, 0.25), hold("50%", 0.25, 0.5), hold("75%", 0.25, 0.75), hold("100%", 0.25, 1)),
    "spike": (hold("before", 0.3, 0.1), hold("spike", 0.3, 1), hold("after", 0.4, 0.1)),
    "soak": (Stage("ramp up", 0.05, 0, 1), hold("steady", 0.95, 1)),
    "recovery": (hold("before", 0.2, 0.1), hold("overload", 0.4, 1), hold("recovery", 0.4, 0.1)),
}
# Where thresholds apply. Slow answers are expected during an overload, so what counts is the time after it.
JUDGED = {"recovery": "recovery"}


def at(profile: str, users: int, seconds: float, elapsed: float) -> tuple[str, int]:
    """(stage, active users). Always at least one user and never more than `users`."""
    begin = 0.0
    stages = PROFILES[profile]
    for s in stages:
        length = s.share * seconds
        if elapsed < begin + length or s is stages[-1]:
            part = min(1.0, max(0.0, (elapsed - begin) / length))
            level = s.start + (s.end - s.start) * part
            return s.name, min(users, max(1, round(users * level)))
        begin += length
    raise AssertionError("a profile has at least one stage")
