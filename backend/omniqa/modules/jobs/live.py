"""Live pictures of a running test, and a person taking over. Everything is in Redis for seconds and never in the database.

A worker sends pictures only while somebody watches. Whoever takes over holds one job: the worker then waits, and applies
what that person clicks and types to the same browser, behind the same network rules. Without Redis there are no live
pictures, and tests run as usual.
"""

import json
from dataclasses import dataclass

import redis
from omniqa_contracts.protocol import LiveFrame, LiveInput, LiveReply

from ...core.errors import Conflict, Unavailable
from ...core.events import redis_client

WATCH = 12  # seconds without a question until nobody watches any more
FRAME = 20
HOLD = 20  # a person's page asks several times a second
HOLD_AGENT = 120  # an AI agent thinks between two calls
MOST_INPUTS = 200


@dataclass
class View:
    jobs: list[dict]  # [{"job_id", "operation", "control"}]
    job_id: str | None = None
    number: int = 0
    frame: LiveFrame | None = None
    holder: str | None = None


def _watch(run_id: str) -> str:
    return f"live:{run_id}:watch"


def _jobs(run_id: str) -> str:
    return f"live:{run_id}:jobs"


def _frame(job_id: str) -> str:
    return f"live:{job_id}:frame"


def _hold(job_id: str) -> str:
    return f"live:{job_id}:hold"


def _inputs(job_id: str) -> str:
    return f"live:{job_id}:inputs"


# ---------------------------------------------------------------- for workers
def watched(run_id: str) -> bool:
    try:
        return bool(redis_client().exists(_watch(run_id)))
    except redis.RedisError:
        return False


def held(job_id: str) -> bool:
    try:
        return bool(redis_client().exists(_hold(job_id)))
    except redis.RedisError:
        return False


def exchange(run_id: str, job_id: str, operation: str, frame: LiveFrame) -> LiveReply:
    """Stores the newest picture and hands out what the holder did since the last call."""
    try:
        with redis_client().pipeline() as p:
            if frame.data:
                p.hset(_frame(job_id), mapping={"frame": frame.model_dump_json()})
                p.hincrby(_frame(job_id), "number", 1)
            p.expire(_frame(job_id), FRAME)
            p.hset(_jobs(run_id), job_id, json.dumps({"job_id": job_id, "operation": operation, "control": frame.control}))
            p.expire(_jobs(run_id), FRAME)
            p.exists(_watch(run_id))
            p.exists(_hold(job_id))
            p.lrange(_inputs(job_id), 0, -1)
            p.delete(_inputs(job_id))
            *_, watch, hold, inputs, _ = p.execute()
    except redis.RedisError:
        return LiveReply(watch=False, held=False)
    return LiveReply(watch=bool(watch or hold), held=bool(hold),
                     inputs=[LiveInput.model_validate_json(i) for i in inputs] if hold else [])


def forget(run_id: str | None, job_id: str) -> None:
    """When a job ends."""
    if not run_id:
        return
    try:
        with redis_client().pipeline() as p:
            p.hdel(_jobs(run_id), job_id)
            p.delete(_frame(job_id), _hold(job_id), _inputs(job_id))
            p.execute()
    except redis.RedisError:
        pass  # it expires


# ---------------------------------------------------------------- for people and their agents
def view(run_id: str, principal: str, *, agent: bool, job_id: str | None = None, after: int = 0) -> View:
    """The newest picture, unless the caller has it already. Asking is what keeps the pictures coming."""
    try:
        r = redis_client()
        r.set(_watch(run_id), "1", ex=WATCH)
        jobs = sorted((json.loads(j) for j in r.hvals(_jobs(run_id))), key=lambda j: j["job_id"])
        # A job that ended without a word leaves its entry, but no picture.
        jobs = [j for j in jobs if r.exists(_frame(j["job_id"]))]
        chosen = next((j["job_id"] for j in jobs if j["job_id"] == job_id), jobs[0]["job_id"] if jobs else None)
        if chosen is None:
            return View(jobs=[])
        stored, holder = r.hgetall(_frame(chosen)), r.get(_hold(chosen))
        if holder == principal:
            r.expire(_hold(chosen), HOLD_AGENT if agent else HOLD)
    except redis.RedisError:
        raise Unavailable("Live pictures are not available right now.", code="live_unavailable") from None
    number = int(stored.get("number", 0))
    new = "frame" in stored and (number != after or chosen != job_id)
    return View(jobs, chosen, number, LiveFrame.model_validate_json(stored["frame"]) if new else None, holder)


def take(job_id: str, principal: str, *, agent: bool) -> None:
    try:
        r = redis_client()
        if not r.set(_hold(job_id), principal, ex=HOLD_AGENT if agent else HOLD, nx=True) and r.get(_hold(job_id)) != principal:
            raise Conflict("Somebody else has taken over this test.", code="live_held")
    except redis.RedisError:
        raise Unavailable("Taking over is not possible right now.", code="live_unavailable") from None


def release(job_id: str, principal: str) -> None:
    _need_holder(job_id, principal)
    redis_client().delete(_hold(job_id), _inputs(job_id))


def send(job_id: str, principal: str, inputs: list[LiveInput]) -> None:
    _need_holder(job_id, principal)
    try:
        with redis_client().pipeline() as p:
            p.rpush(_inputs(job_id), *[i.model_dump_json() for i in inputs])
            p.ltrim(_inputs(job_id), -MOST_INPUTS, -1)
            p.expire(_inputs(job_id), HOLD)
            p.execute()
    except redis.RedisError:
        raise Unavailable("The test did not get this. Try again.", code="live_unavailable") from None


def _need_holder(job_id: str, principal: str) -> None:
    try:
        holder = redis_client().get(_hold(job_id))
    except redis.RedisError:
        raise Unavailable("Taking over is not possible right now.", code="live_unavailable") from None
    if holder != principal:
        raise Conflict("You do not have control of this test any more. Take over again.", code="live_not_held")
