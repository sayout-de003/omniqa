"""mobile.discover: finds the screens of an app and how to reach them, within the job's budget.

Every action starts from a known screen: the app is started again and the path to that screen repeated when needed. In
Observe mode nothing is tapped, because nobody can tell from outside which button of a native app changes data.
"""

import hashlib
import re
import time
from collections import deque
from dataclasses import dataclass, field

from omniqa_contracts.discovery import ControlInfo, DiscoveryBundle, Observation, PageState, Transition
from omniqa_contracts.enums import Autonomy, EvidenceType, Severity
from omniqa_contracts.scenario import Target

from ..desktop.driver import DriverError
from ..errors import EnvironmentFailure, InfrastructureError, PolicyBlocked
from .device import Device, open_device
from .handler import finish, policy_problem, prepare_build
from .screen import heading, matches, shape

SETTLE_SECONDS = 4.0
LAST_SECONDS = 60  # kept free to upload the result and reset the device
# Never tapped: it could lose data, spend money, reach other people or end the session.
RISKY = re.compile(
    r"\b(delete|remove|destroy|erase|wipe|purge|reset|clear|revoke|deactivate|disable|unsubscribe|suspend|block|"
    r"close account|pay|purchase|buy|order|subscribe|transfer|refund|donate|publish|post|send|invite|share|call|emergency|"
    r"sos|approve|reject|archive|log ?out|sign ?out|log ?off|exit|quit)\b|🗑", re.I)
_KINDS = {"button": "button", "link": "link", "textbox": "input", "searchbox": "input", "checkbox": "checkbox",
          "switch": "checkbox", "radio": "radio", "combobox": "select", "menuitem": "menu"}
_TAPPED = {"button", "link", "listitem", "tab", "menuitem", "option", "img"}
_FATAL = {"helper_failed", "permission", "not_installed", "no_window"}


@dataclass
class Screen:
    page: PageState
    path: list[Target]
    controls: list[dict]
    todo: deque[ControlInfo] = field(default_factory=deque)


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def target_for(controls: list[dict], c: dict) -> Target | None:
    """A locator that finds exactly this control, or None."""
    options = []
    if c["test_id"]:
        options.append({"test_id": c["test_id"]})
    if c["name"] and len(c["name"]) <= 120:
        options.append({"role": c["role"], "name": c["name"]})
    for o in options:
        target = Target(description=c["name"][:120], **o)
        if [m["id"] for m in matches(controls, target)] == [c["id"]]:
            return target
    return None


class Explorer:
    family, verb, risky = "mobile", "Tap", RISKY  # desktop apps are explored the same way, with other words

    def __init__(self, ctx, device: Device):
        self.ctx, self.device = ctx, device
        self.screens: dict[str, Screen] = {}
        self.bundle = DiscoveryBundle(base_url=f"app://{ctx.input.app_id}")
        self.current: str | None = None
        self.may_tap = ctx.policy.autonomy != Autonomy.OBSERVE and (
            not ctx.policy.is_production or ctx.policy.allow_destructive)

    # ---- looking
    def look(self) -> tuple[str, list[dict]]:
        """The key and the controls of the screen once it stops changing."""
        until = time.monotonic() + SETTLE_SECONDS
        last = None
        while True:
            self.ctx.check_cancelled()
            controls = self.device.snapshot()["controls"]
            now = (self.device.place(), shape(controls))
            if (now == last and controls) or time.monotonic() > until:
                return hashlib.sha256(repr(now).encode()).hexdigest()[:12], controls
            last = now
            time.sleep(0.3)

    def record(self, key: str, controls: list[dict], path: list[Target]) -> Screen:
        title = heading(controls)
        place = re.sub(r"(Activity|Screen)$", "", self.device.place().rsplit(".", 1)[-1])
        route = "/" if not self.screens else "/" + (slug(title) or slug(place) or key)
        infos = []
        for c in controls:
            if c["role"] not in _KINDS and not c["tapped"]:
                continue
            target = target_for(controls, c)
            if target is None:  # nothing tells it apart from another control
                continue
            typed = c["role"] in ("textbox", "searchbox")
            infos.append(ControlInfo(
                kind=_KINDS.get(c["role"], "other"), name=(c["name"] or c["placeholder"])[:200], target=target,
                input_type="password" if c["secure"] else "text" if typed else None, field_name=c["test_id"] or None,
                disabled=not c["enabled"], destructive_hint=bool(self.risky.search(f"{c['name']} {c['test_id'].replace('_', ' ')}")),
                attributes={"scrolls": "true"} if c["scrolls"] else {}))
        try:
            shot = self.ctx.upload(type=EvidenceType.SCREENSHOT, mime_type="image/png", label=f"Screen {title or route}",
                                   data=self.device.screenshot(), extra={"route": route})
        except DriverError:  # some apps forbid pictures of a screen
            shot = None
        texts = [c["name"] for c in controls if c["role"] == "text" and c["name"]]
        page = PageState(key=f"{route}#{key}", url=f"app://{self.ctx.input.app_id}{route}", route=route, title=title or place,
                         heading=title, roles=["guest"], controls=infos, text_excerpt=" ".join(texts)[:1000],
                         dialogs=[c["name"] for c in controls if c["role"] == "dialog"][:5], screenshot_evidence_id=shot)
        taps = {c["id"]: c for c in controls if c["role"] in _TAPPED and c["enabled"]
                and not c["selected"]}  # the current tab does nothing, and that is right
        screen = Screen(page, path, controls)
        if self.may_tap and len(path) < self.ctx.policy.budget.max_depth:
            for info in infos:
                found = matches(controls, info.target)
                if found and found[0]["id"] in taps:
                    if info.destructive_hint:
                        self.bundle.coverage.actions_skipped_by_policy += 1
                    else:
                        screen.todo.append(info)
        self.screens[key] = screen
        self.bundle.pages.append(page)
        self.ctx.event("state.discovered", f"{route} ({title or place})", route=route)
        return screen

    # ---- moving
    def tap(self, target: Target) -> bool:
        found = matches(self.device.snapshot()["controls"], target)
        if len(found) != 1:
            return False
        x, y, w, h = found[0]["bounds"]
        self.device.tap(x + w / 2, y + h / 2)
        self.bundle.coverage.actions_taken += 1
        return True

    def restart(self) -> str:
        if self.device.expected != "stopped":
            self.device.terminate()
        self.device.launch(self.ctx.input.app_id)
        key, controls = self.look()
        if controls and key not in self.screens:  # for example the screen after a first-run introduction
            self.record(key, controls, [])
        return key

    def go_to(self, key: str) -> bool:
        if self.current == key:
            return True
        self.current = self.restart()
        for target in self.screens[key].path:
            if not self.tap(target):
                return False
            self.current = self.look()[0]
        return self.current == key

    def finished(self) -> str | None:
        budget = self.ctx.policy.budget
        if self.ctx.remaining_seconds() < LAST_SECONDS:
            return "time"
        if self.bundle.coverage.actions_taken >= budget.max_actions:
            return "actions"
        return "states" if len(self.screens) >= budget.max_states else None

    # ---- the walk
    def run(self) -> None:
        self.device.launch(self.ctx.input.app_id)
        key, controls = self.look()
        if what := self.device.crash():
            self.crashed(what, None, None)
            self.bundle.coverage.stop_reason = "The app crashed when it was started."
            return
        self.record(key, controls, [])
        self.current = key
        reasons = {"time": "The time was used up.", "actions": "The allowed number of actions was used up.",
                   "states": "The allowed number of screens was reached."}
        while waiting := [k for k, s in self.screens.items() if s.todo]:
            if stop := self.finished():
                self.bundle.coverage.stop_reason = reasons[stop]
                return
            # Stay on this screen while it has something to try; it saves a restart.
            key = self.current if self.current in waiting else min(waiting, key=lambda k: len(self.screens[k].path))
            screen = self.screens[key]
            info = screen.todo.popleft()
            try:
                if not self.go_to(key):
                    if self.recover(None, None):
                        continue
                    self.ctx.event("log", f"{screen.page.route} could not be reached again.")
                    screen.todo.clear()
                    continue
                self.try_control(key, info)
            except DriverError as e:
                if e.code in _FATAL:
                    raise
                self.ctx.event("log", f"{info.name}: {e}", code=e.code)
                self.current = None
        self.bundle.coverage.stop_reason = (
            "Every control that is safe to tap was tried." if self.may_tap
            else "Only the first screen was recorded, because a tap could change data here.")

    def try_control(self, key: str, info: ControlInfo) -> None:
        screen = self.screens[key]
        if not self.tap(info.target):
            return
        info.explored = True
        after, controls = self.look()
        if self.recover(screen, info):
            return
        if not controls:  # another app came to the front
            self.current = None
            return
        self.current = after
        if after == key:
            return
        if after not in self.screens:
            self.record(after, controls, [*screen.path, info.target])
        self.bundle.transitions.append(Transition(from_key=screen.page.key, to_key=self.screens[after].page.key,
                                                  action=f"{self.verb.lower()} {info.name or info.target.test_id}", target=info.target))

    def recover(self, screen: Screen | None, info: ControlInfo | None) -> bool:
        """Whether the app had crashed. It is recorded, and the walk goes on from the start."""
        what = self.device.crash()
        if not what:
            return False
        self.crashed(what, screen, info)
        self.device.after_crash()
        self.current = None
        return True

    def crashed(self, what: str, screen: Screen | None, info: ControlInfo | None) -> None:
        route = screen.page.route if screen else "/"
        name = (info.name or info.target.test_id or "a control") if info else ""
        where = f"when {name!r} on {route} is {'tapped' if self.verb == 'Tap' else 'clicked'}" if info else "while it was explored" if self.screens else "when it starts"
        key = f"{self.family}.crash:{route}:{slug(name) or 'start'}"
        if any(o.key == key for o in self.bundle.observations):
            return
        path = [*(screen.path if screen else []), *([info.target] if info else [])]
        self.bundle.observations.append(Observation(
            key=key, kind="app_crash", title=f"The app crashes {where}", detail=what[:4000],
            page_url=f"app://{self.ctx.input.app_id}{route}", severity=Severity.HIGH,
            reproduction=["Start the app", *(f"{self.verb} {t.description or t.name or t.test_id}" for t in path)],
            target=info.target if info else None,
            data={"expected": "The app keeps running", "actual": what.splitlines()[0][:500],
                  "path": [t.model_dump(mode="json", exclude_none=True) for t in path], "known_path": bool(info or not self.screens)}))


def discover(ctx, opener=open_device) -> dict:
    if problem := policy_problem(ctx, ctx.input.app_id):
        raise PolicyBlocked(problem)
    path, info = prepare_build(ctx)
    started = time.monotonic()
    device = server = None
    try:
        device, server = opener(ctx, ctx.input.platform, ctx.input.app_id, ctx.input.device, tick=ctx.check_cancelled,
                                executable=info.executable if info else "")
        if path:
            device.install(path)
        explorer = Explorer(ctx, device)
        try:
            explorer.run()
        except DriverError as e:
            if not explorer.screens:
                raise
            explorer.bundle.coverage.stop_reason = f"The device stopped answering. {e}"  # what was found is still true
        bundle, cover = explorer.bundle, explorer.bundle.coverage
        cover.states_discovered = len(bundle.pages)
        cover.controls_discovered = sum(len(p.controls) for p in bundle.pages)
        cover.controls_explored = sum(c.explored for p in bundle.pages for c in p.controls)
        id_ = ctx.upload_json(EvidenceType.DISCOVERY_BUNDLE, bundle, "Mobile discovery")
    except DriverError as e:
        if e.code == "not_allowed":
            raise PolicyBlocked(str(e)) from None
        if e.code in ("permission", "helper_failed"):
            raise InfrastructureError(str(e)) from None
        raise EnvironmentFailure(str(e)) from None
    finally:
        finish(ctx, device, server)
        ctx.usage["mobile_seconds"] = ctx.usage.get("mobile_seconds", 0) + time.monotonic() - started
    return {"bundle_evidence_id": id_, "coverage": cover.model_dump()}
