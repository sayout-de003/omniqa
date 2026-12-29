from types import SimpleNamespace

from omniqa.modules.mobile.scenarios import generate
from omniqa.modules.mobile.service import belongs_elsewhere
from omniqa_contracts.discovery import (
    ControlInfo,
    DiscoveryBundle,
    Observation,
    PageState,
    Transition,
)
from omniqa_contracts.scenario import ScenarioSpec, Target

APP = "dev.omniqa.sample"


def control(name, kind="button", **kw):
    role = "textbox" if kind == "input" else "button"
    return ControlInfo(kind=kind, name=name, target=Target(role=role, name=name, description=name), **{"explored": True, **kw})


def bundle():
    controls = [control("PIN", "input", input_type="password"), control("Your name", "input", input_type="text"),
                control("Settings"), control("Help"), control("Crash"), control("Delete", destructive_hint=True, explored=False)]
    main = PageState(key="/#a", url=f"app://{APP}/", route="/", title="Greeter", heading="Greeter", controls=controls)
    settings = PageState(key="/settings#b", url=f"app://{APP}/settings", route="/settings", title="Settings", heading="Settings")
    crash = Observation(key="mobile.crash:/:crash", kind="app_crash", title="The app crashes when 'Crash' on / is tapped",
                        page_url=f"app://{APP}/", target=controls[4].target,
                        data={"known_path": True, "path": [controls[4].target.model_dump(mode="json", exclude_none=True)]})
    return DiscoveryBundle(base_url=f"app://{APP}", pages=[main, settings], observations=[crash], transitions=[
        Transition(from_key="/#a", to_key="/settings#b", action="tap", target=controls[2].target)])


def by_key(specs):
    return {s.key.removeprefix(f"mobile.{specs[0].adapter}.{APP}."): s for s in specs}


def kinds(step):
    return [a.kind for a in step.assertions]


def test_scenarios_cover_the_life_of_an_app():
    found = by_key(generate(bundle(), "android"))
    assert {"launch", "restart", "offline", "rotate.a", "background.a", "rotate.settings-b", "tap.a.help"} <= set(found)
    turned = found["rotate.a"]
    assert [s.do.action for s in turned.steps] == ["launch_app", "fill", "extract", "device", "device"]
    assert turned.steps[1].do.target.name == "Your name"  # never the password field
    assert turned.steps[3].assertions[1].value == "{{vars.typed}}"
    assert found["offline"].cleanup[0].do.do == "network_on"


def test_a_crash_is_repeated_under_the_key_of_its_observation():
    specs = generate(bundle(), "android")
    crash = next(s for s in specs if s.key == "obs.mobile.crash:/:crash")
    assert crash.steps[-1].assertions[0].oracle == "universal" and crash.mutates_state
    assert not any(k.endswith(".crash") and k.startswith("tap") for k in by_key(specs[1:]))


def test_taps_expect_a_reaction_and_skip_risky_controls():
    found = by_key(generate(bundle(), "android"))
    assert kinds(found["tap.a.help"].steps[-1]) == ["state_changed", "app_running"]
    assert found["tap.a.settings"].steps[-1].assertions[-1].value == "Settings"
    assert all(s.mutates_state for k, s in found.items() if k.startswith("tap."))
    assert "tap.a.delete" not in found


def test_ios_has_no_offline_scenario_and_every_scenario_can_pass():
    specs = generate(bundle(), "ios")
    assert "offline" not in by_key(specs) and {s.adapter for s in specs} == {"ios"}
    assert all(any(x.assertions for x in s.steps) for s in specs)
    assert len({s.key for s in specs}) == len(specs)


def test_an_app_that_crashes_at_start_still_gets_its_scenario():
    crash = Observation(key="mobile.crash:/:start", kind="app_crash", title="The app crashes when it starts",
                        page_url=f"app://{APP}/", data={"known_path": True, "path": []})
    specs = generate(DiscoveryBundle(base_url=f"app://{APP}", observations=[crash]), "android")
    assert [s.key for s in specs] == ["obs.mobile.crash:/:start"]
    assert generate(DiscoveryBundle(base_url=f"app://{APP}"), "android") == []


def test_a_run_leaves_out_scenarios_of_other_environments():
    def spec(adapter, do):
        return ScenarioSpec.model_validate({"key": "k", "title": "t", "category": "ui", "adapter": adapter,
                                            "steps": [{"title": "s", "do": do}]})

    web = spec("browser", {"action": "navigate", "url": "/"})
    app = spec("android", {"action": "launch_app", "app": APP})
    phone, site = SimpleNamespace(base_url="", allowed_apps=[APP]), SimpleNamespace(base_url="https://x", allowed_apps=[])
    other = SimpleNamespace(base_url="", allowed_apps=["com.other"])
    assert not belongs_elsewhere("android", phone, app) and not belongs_elsewhere(None, site, web)
    assert belongs_elsewhere("android", phone, web) and belongs_elsewhere(None, site, app)
    desktop = spec("desktop", {"action": "launch_app", "app": APP})
    assert not belongs_elsewhere(None, phone, desktop) and belongs_elsewhere("android", phone, desktop)
    assert belongs_elsewhere(None, other, desktop) and belongs_elsewhere(None, phone, web)
    assert belongs_elsewhere("ios", phone, app) and belongs_elsewhere("android", other, app)
