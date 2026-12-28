"""From stored captures to findings, walkthroughs and the API."""

import io

import pytest
from omniqa.adapters.llm.base import LLMReply
from omniqa.agents import runner
from omniqa.agents.contracts import ProposedConcern, UxReview, WalkthroughAnswer
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.evidence.service import store
from omniqa.modules.ux.service import review_run
from omniqa_contracts.discovery import DiscoveryBundle, FormInfo, PageState, Transition
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.quality import UxCapture, UxElement
from omniqa_contracts.scenario import Target
from PIL import Image
from sqlalchemy import func, select
from test_intelligence_pipeline import new_run

BASE = "https://shop.example.com"
STYLE = {"background": "#1a56db", "surface": "#ffffff", "color": "#ffffff", "font_size": "16"}


@pytest.fixture
def org(make_org):
    return make_org()


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    monkeypatch.setattr(runner, "get_provider", lambda: None)


class Seer:
    """A model that reads pictures and says one useful and one invented thing."""

    name = "fake"

    def __init__(self, sees=True):
        self.calls, self.sees = [], sees

    def accepts_images(self, _model_class):
        return self.sees

    def complete(self, **kw):
        self.calls.append(kw)

        def concern(title, ref):
            return ProposedConcern(title=title, criterion="match_with_real_world", refs=[ref], detail="The price is not named.", suggestion="Name it.", confidence="medium")

        # Screens are numbered from the last step back, so s1 is the form.
        reply = UxReview(answers=[WalkthroughAnswer(step=2, question="goal", answer="yes", reason="An account is what this person wants.", refs=["s1.e2"])],
                         concerns=[concern("Nothing says what an account costs", "s1.e2"), concern("Invented", "s1.e77")])
        return LLMReply(text=reply.model_dump_json(), input_tokens=100, output_tokens=20, model="m")


def el(ref, tag, name, **kw):
    return UxElement(ref=ref, tag=tag, name=name, text=name, box=(20, 100, 160, 44), interactive=True, landmark="main", group="main-1", **{"style": STYLE} | kw)


def bundle():
    form = FormInfo(key="join", purpose="register", method="post", action="/join")
    pages = [PageState(key="home", url=f"{BASE}/", route="/", heading="Welcome", roles=["guest"], status=200),
             PageState(key="join", url=f"{BASE}/join", route="/join", heading="Join us", roles=["guest"], status=200, forms=[form])]
    return DiscoveryBundle(base_url=BASE, pages=pages, transitions=[
        Transition(from_key="home", to_key="join", action="click Click here", target=Target(role="link", name="Click here"))])


def record(db, org, *, link="Click here", button="Create account", kind="full", **run):
    """A run with two captured pages. `link` is the only way to the form."""
    run_id = new_run(db, org, kind=kind, **run)

    def save(type_, data, mime="application/json"):
        return store(db, project_id=org.project_id, run_id=run_id, type=type_, data=data, mime_type=mime).id

    picture = io.BytesIO()
    Image.new("RGB", (1280, 2400), "#ffffff").save(picture, "PNG")
    shot = save(EvidenceType.SCREENSHOT, picture.getvalue(), "image/png")
    for route, heading, elements in (
            ("/", "Welcome", [el("e1", "a", link, href="/join")]),
            ("/join", "Join us", [UxElement(ref="e1", tag="input", name="Email", label="Email", input_type="email", box=(20, 200, 300, 44), interactive=True, form="f1", landmark="main"),
                                  el("e2", "button", button, input_type="submit", form="f1")])):
        c = UxCapture(url=BASE + route, route=route, viewport=(1280, 800), title=heading, headings=[(1, heading)], elements=elements, text_excerpt=heading,
                      screenshot_evidence_id=shot, not_checked=["1 form(s) were not submitted empty"] if route == "/join" else [])
        save(EvidenceType.UX_CAPTURE, c.model_dump_json().encode())
    save(EvidenceType.DISCOVERY_BUNDLE, bundle().model_dump_json().encode())
    return run_id


def show(client, org, **params):
    r = client.get(f"/api/v1/projects/{org.project_id}/ux", params=params, headers=org.headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_without_a_model_measurements_speak_and_the_rest_is_unknown(org, client):
    with tenant_session(org.org_id) as db:
        run_id = record(db, org)
        ids = review_run(db, run_id)
        assert review_run(db, run_id) == ids  # repeating it adds nothing
        assert db.scalar(select(func.count()).select_from(m.Finding)) == len(ids) == 1
        assert db.scalar(select(func.count()).select_from(m.Walkthrough)) == 1
    out = show(client, org)
    assert (out["run_id"], out["pages"], out["model"]) == (run_id, 2, "no_model")
    (c,) = out["concerns"]
    assert (c["classification"], c["severity"], c["confidence"], c["evidence_level"]) == ("ux_concern", "low", "medium", "deterministic")
    assert "WCAG 2.4.4" in c["criterion"] and c["why"] and c["suggestion"] and c["measured"] and c["evidence_ids"]
    assert [(e["route"], e["ref"], e["box"]) for e in c["elements"]] == [("/", "e1", [20, 100, 160, 44])]
    assert out["improvements"] == out["defects"] == out["suppressed"] == []
    (w,) = out["walkthroughs"]
    first = {a["question"]: a for a in w["steps"][0]["answers"]}
    assert w["author"] == "system" and [s["screen"] for s in w["steps"]] == ["/", "/join"]
    assert (first["goal"]["answer"], first["notice"]["answer"], first["understand"]["answer"]) == ("unknown", "yes", "no")
    reasons = {x["reason"] for x in out["not_reviewed"]}
    assert "No model is configured." in reasons and "1 form(s) were not submitted empty" in reasons


@pytest.mark.parametrize(("provider", "config", "model"), [(Seer(sees=False), {}, "no_vision"), (Seer(), {"use_llm": False}, "off")], ids=["blind", "off"])
def test_a_model_that_may_not_or_cannot_look_is_not_asked(org, client, monkeypatch, provider, config, model):
    monkeypatch.setattr(runner, "get_provider", lambda: provider)
    with tenant_session(org.org_id) as db:
        review_run(db, record(db, org, config=config))
    assert show(client, org)["model"] == model and provider.calls == []


def test_a_model_adds_interpretation_that_is_marked_as_such(org, client, monkeypatch):
    seer = Seer()
    monkeypatch.setattr(runner, "get_provider", lambda: seer)
    with tenant_session(org.org_id) as db:
        review_run(db, record(db, org))
    out = show(client, org)
    assert out["model"] == "used" and [i.label for i in seer.calls[0]["images"]] == ["s1", "s2"]
    assert (seer.calls[0]["images"][0].width, seer.calls[0]["images"][0].height) == (1254, 1568)  # two windows high, then scaled
    said = [c for c in out["concerns"] if c["evidence_level"] == "ai_interpretation"]
    assert [(c["title"], c["classification"], c["severity"], c["confidence"]) for c in said] == [("Nothing says what an account costs", "ux_concern", "low", "medium")]
    assert out["defects"] == []
    goal = out["walkthroughs"][0]["steps"][1]["answers"][0]
    assert (goal["question"], goal["answer"], goal["by"]) == ("goal", "yes", "model")
    with tenant_session(org.org_id) as db:
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.actor_id == "agent:ux_review"))
        assert event.data["images"] == 2


def test_unchanged_screens_are_not_reviewed_again(org, client, monkeypatch):
    seer = Seer()
    monkeypatch.setattr(runner, "get_provider", lambda: seer)
    with tenant_session(org.org_id) as db:
        first = review_run(db, record(db, org))
    with tenant_session(org.org_id) as db:
        assert set(review_run(db, record(db, org))) == set(first)
    assert len(seer.calls) == 1
    out = show(client, org)
    assert out["model"] == "reused" and out["walkthroughs"][0]["steps"][1]["answers"][0]["by"] == "model"
    with tenant_session(org.org_id) as db:
        review_run(db, record(db, org, button="Join"))
    assert len(seer.calls) == 2


def test_a_model_that_comes_later_looks_at_what_nobody_reviewed(org, monkeypatch):
    with tenant_session(org.org_id) as db:
        review_run(db, record(db, org))
    seer = Seer()
    monkeypatch.setattr(runner, "get_provider", lambda: seer)
    with tenant_session(org.org_id) as db:
        review_run(db, record(db, org))
    assert len(seer.calls) == 1


def test_a_concern_closes_when_the_next_build_no_longer_shows_it(org, client):
    with tenant_session(org.org_id) as db:
        (fid,) = review_run(db, record(db, org, commit_sha="a" * 40))
    with tenant_session(org.org_id) as db:
        assert review_run(db, record(db, org, commit_sha="b" * 40, link="Create an account")) == []
        assert db.get(m.Finding, fid).status == "verified_fixed"
    assert show(client, org)["concerns"] == []


def test_dismissed_findings_disappear_from_the_overview(org, client):
    with tenant_session(org.org_id) as db:
        run_id = record(db, org)
        (fid,) = review_run(db, run_id)
    assert len(show(client, org, run_id=run_id)["concerns"]) == 1
    with tenant_session(org.org_id) as db:
        db.get(m.Finding, fid).status = "dismissed"
    assert show(client, org, run_id=run_id)["concerns"] == []


def test_what_an_audit_left_out_is_named(org, client):
    with tenant_session(org.org_id) as db:
        run_id = record(db, org)
        for n, (status, output) in enumerate([("completed", {"skipped": [{"url": f"{BASE}/slow", "reason": "It did not answer."}]}), ("failed", {})]):
            db.add(m.TestJob(organization_id=org.org_id, project_id=org.project_id, run_id=run_id, idempotency_key=f"{run_id}:{n}", operation="browser.audit",
                             payload={"input": {"urls": [f"{BASE}/slow", f"{BASE}/gone"], "checks": ["ux"], "role": None}}, status=status, result={"output": output, "error": "lost"}))
        db.flush()
        review_run(db, run_id)
    missing = {x["what"]: x["reason"] for x in show(client, org)["not_reviewed"]}
    assert missing[f"{BASE}/slow"] == "It did not answer." and f"{BASE}/gone" in missing
    assert "did not finish" in missing["2 page(s) as guest"]


def test_a_run_that_looked_at_nothing_leaves_no_trace(org, client):
    with tenant_session(org.org_id) as db:
        run_id = new_run(db, org)
        assert review_run(db, run_id) == [] and "ux" not in db.get(m.TestRun, run_id).summary
    out = show(client, org)
    assert out["run_id"] is None and out["walkthroughs"] == out["concerns"] == []
