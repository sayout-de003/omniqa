"""Rules from code, from the running application and from people, over several analyses."""

import sys
from pathlib import Path

import pytest
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.application_model import service as model
from omniqa.modules.business_rules import service as rules
from omniqa.modules.knowledge_graph import service as graph
from omniqa_contracts.discovery import SourceRef
from omniqa_contracts.quality import LimitRule, SourceRule
from omniqa_contracts.scenario import ScenarioSpec
from sqlalchemy import select

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent / "unit")]
from intelligence_fixtures import analysis, discovery  # noqa: E402
from test_intelligence_pipeline import MANUAL, discover, execute, new_run  # noqa: E402


@pytest.fixture
def org(make_org):
    return make_org()


def source(key, definition):
    return SourceRule(key=key, statement=f"About {key}.", definition=definition, confidence="high",
                      ref=SourceRef(path="shop/gadgets.py", line_start=1, line_end=2)).model_dump(mode="json")


def price(maximum, key="limit:gadget.price:GadgetIn"):
    return source(key, LimitRule(entity="gadget", field="price", maximum=maximum))


def repository(db, org, name="shop"):
    repo = m.Repository(organization_id=org.org_id, project_id=org.project_id, provider="git", full_name=f"https://git.example.com/{name}.git", state="ready")
    db.add(repo)
    db.flush()
    return repo.id


def analyze(db, org, repo_id, *found, **kw):
    snap = m.RepositorySnapshot(organization_id=org.org_id, repository_id=repo_id, commit_sha="b" * 40)
    db.add(snap)
    db.flush()
    graph.ingest_analysis(db, None, snap.id, analysis().model_copy(update={"rules": list(found), **kw}))


def rows(db, org):
    return {r.key: r for r in db.scalars(select(m.BusinessRule).where(m.BusinessRule.project_id == org.project_id))}


KEY = "limit:gadget.price:GadgetIn"


def test_a_rule_changes_disappears_and_returns_with_the_code(org):
    with tenant_session(org.org_id) as db:
        repo = repository(db, org)
        analyze(db, org, repo, price(100))
        r = rows(db, org)[KEY]
        assert (r.provenance, r.status, r.last_result, r.source_refs[0]["path"]) == ("source_derived", "proposed", "not_tested", "shop/gadgets.py")
        assert rules.is_binding(r)
        r.last_result = "held"
        analyze(db, org, repo, price(100))
        assert len(rows(db, org)) == 1 and r.last_result == "held"
        analyze(db, org, repo, price(200))
        assert r.definition["maximum"] == 200 and r.last_result == "not_tested"
        analyze(db, org, repo)
        assert r.status == "outdated" and rules.usable(db, org.project_id) == []
        analyze(db, org, repo, price(200))
        assert r.status == "proposed" and [x.id for x in rules.usable(db, org.project_id)] == [r.id]


def test_an_analysis_that_failed_to_read_rules_outdates_none(org):
    with tenant_session(org.org_id) as db:
        repo = repository(db, org)
        analyze(db, org, repo, price(100))
        analyze(db, org, repo, unresolved=["Business rules could not be read (KeyError)."])
        assert rows(db, org)[KEY].status == "proposed"


def test_one_repository_does_not_outdate_the_rules_of_another(org):
    with tenant_session(org.org_id) as db:
        a, b = repository(db, org), repository(db, org, "admin")
        analyze(db, org, a, price(100))
        analyze(db, org, b)
        assert rows(db, org)[KEY].status == "proposed"
        analyze(db, org, b, price(150))  # the same name with another limit: both claims stay, and they contradict each other
        found = list(rows(db, org).values())
        assert sorted(r.definition["maximum"] for r in found) == [100, 150]
        assert all(r.conflicts for r in found) and not any(rules.is_binding(r) for r in found)


def test_decisions_survive_a_new_analysis(org, client):
    base = f"/api/v1/projects/{org.project_id}/rules"
    with tenant_session(org.org_id) as db:
        repo = repository(db, org)
        analyze(db, org, repo, price(100), price(5, "limit:gadget.price:Other"))
        ids = {k: r.id for k, r in rows(db, org).items()}
    assert client.post(f"{base}/{ids[KEY]}/confirm", headers=org.headers).json()["provenance"] == "user_specified"
    assert client.post(f"{base}/{ids['limit:gadget.price:Other']}/reject", headers=org.headers).json()["status"] == "rejected"
    with tenant_session(org.org_id) as db:
        analyze(db, org, repo, price(300), price(5, "limit:gadget.price:Third"))
        found = rows(db, org)
        assert found[KEY].definition["maximum"] == 100 and found[KEY].status == "confirmed" and found[KEY].conflicts == []
        other = next(r for k, r in found.items() if k.startswith(KEY + "~"))
        assert other.definition["maximum"] == 300 and other.conflicts == [found[KEY].id]
        # What a person rejected is not used, even when another place in the code says it too.
        assert {r.id for r in rules.usable(db, org.project_id)} == {found[KEY].id, other.id}
        analyze(db, org, repo)
        found = rows(db, org)
        assert found[KEY].status == "confirmed" and found["limit:gadget.price:Other"].status == "rejected"
        confirmed = found[KEY].id
    shown = client.get(f"{base}/{confirmed}", headers=org.headers).json()
    assert shown["disputed_by"] == []  # the claim against it has gone


def test_rules_of_the_running_application_are_only_observed(org):
    with tenant_session(org.org_id) as db:
        repo = repository(db, org)
        analyze(db, org, repo, price(100))
        run = new_run(db, org)
        discover(db, org, run)
        seen = {k: r for k, r in rows(db, org).items() if k.startswith("observed:")}
        r = seen["observed:limit:gadget.price:/gadgets/new"]
        assert r.provenance == "observed" and r.status == "proposed" and not rules.is_binding(r) and r.feature_id
        # A run that did not reach the page says nothing about it.
        discover(db, org, new_run(db, org), discovery(pages=[]))
        assert r.status == "proposed"
        bundle = discovery()
        for page in bundle.pages:
            for form in page.forms:
                for c in form.fields:
                    c.attributes = {}
        discover(db, org, new_run(db, org), bundle)
        assert r.status == "outdated" and rows(db, org)[KEY].status == "proposed"


def test_a_form_that_differs_from_the_code_does_not_weaken_the_code(org):
    with tenant_session(org.org_id) as db:
        analyze(db, org, repository(db, org), source(KEY, LimitRule(entity="gadget", field="price", minimum=5)))
        discover(db, org, new_run(db, org))  # min="0"
        found = rows(db, org)
        observed = found["observed:limit:gadget.price:/gadgets/new"]
        assert observed.conflicts == [found[KEY].id] and rules.is_binding(found[KEY])
        assert rules.disputes(db, org.project_id) == {found[KEY].id: [observed.id]}


def test_results_come_from_executions_that_name_the_rule(org):
    from omniqa.modules.scenarios import service as scenarios

    def scenario(db, name, *keys):
        return scenarios.create(db, organization_id=org.org_id, project_id=org.project_id, origin="generated", author="system", state="active",
                                spec=ScenarioSpec.model_validate(MANUAL | {"key": name, "rule_keys": list(keys)}))

    with tenant_session(org.org_id) as db:
        names = ("held", "violated", "once", "blocked", "server")
        analyze(db, org, repository(db, org), *(source(f"limit:gadget.{n}:G", LimitRule(entity="gadget", field=n, maximum=1)) for n in (*names, "untested")))
        s = {n: scenario(db, n, f"limit:gadget.{n}:G") for n in names}
        run = new_run(db, org)
        execute(db, org, run, s["held"], "passed")
        for purpose in ("test", "reproduce"):
            execute(db, org, run, s["violated"], "failed", purpose=purpose)
            execute(db, org, run, s["server"], "failed", purpose=purpose, kind="no_server_error", oracle="universal")
        execute(db, org, run, s["once"], "failed")
        execute(db, org, run, s["once"], "passed", purpose="reproduce")
        execute(db, org, run, s["blocked"], "blocked")
        for _ in range(2):
            rules.record_results(db, run)
        found = rows(db, org)
        got = {n: found[f"limit:gadget.{n}:G"].last_result for n in (*names, "untested")}
        assert got == {"held": "held", "violated": "violated", "once": "blocked", "blocked": "blocked", "server": "blocked", "untested": "not_tested"}
        assert found["limit:gadget.held:G"].last_checked_run_id == run and found["limit:gadget.untested:G"].last_checked_run_id is None


def test_the_api_for_rules(org, client):
    base = f"/api/v1/projects/{org.project_id}/rules"

    def post(definition, **kw):
        return client.post(base, json={"definition": definition, **kw}, headers=org.headers)

    r = post({"type": "limit", "entity": "ticket", "field": "seats", "maximum": 8})
    assert r.status_code == 201 and (r.json()["status"], r.json()["provenance"]) == ("confirmed", "user_specified")
    assert r.json()["statement"] == "Ticket seats must be at most 8."
    one = r.json()["id"]
    assert post({"type": "limit", "entity": "ticket", "field": "seats", "maximum": 8}).status_code == 409
    assert post({"type": "formula", "entity": "ticket", "expression": "__import__('os') == 1"}).status_code == 422
    assert post({"type": "limit", "entity": "ticket", "field": "seats", "minimum": 9, "maximum": 8}).status_code == 422
    other = post({"type": "limit", "entity": "ticket", "field": "seats", "maximum": 4}).json()
    assert other["conflicts"] == [one]
    assert {x["id"] for x in client.get(base + "?conflicting=true", headers=org.headers).json()["items"]} == {one, other["id"]}
    changed = client.patch(f"{base}/{other['id']}", json={"definition": {"type": "limit", "entity": "ticket", "field": "seats", "maximum": 8}}, headers=org.headers).json()
    assert changed["conflicts"] == [] and changed["statement"] == "Ticket seats must be at most 8."
    assert client.patch(f"{base}/{one}", json={"definition": {"type": "statement"}}, headers=org.headers).status_code == 422
    assert client.delete(f"{base}/{one}", headers=org.headers).status_code == 204
    assert client.get(f"{base}/{one}", headers=org.headers).status_code == 404
    with tenant_session(org.org_id) as db:
        analyze(db, org, repository(db, org), price(100))
        read = rows(db, org)[KEY].id
        actions = set(db.scalars(select(m.AuditEvent.action).where(m.AuditEvent.organization_id == org.org_id)))
    assert {"rule.create", "rule.update", "rule.delete"} <= actions
    assert client.delete(f"{base}/{read}", headers=org.headers).status_code == 409
    listed = client.get(base + "?provenance=source_derived&kind=limit&status=proposed", headers=org.headers).json()["items"]
    assert [x["id"] for x in listed] == [read]


# ---------------------------------------------------------------- application model
SHOP = ("products", "cart", "checkout", "orders", "coupons", "refunds", "inventory")


def shop_api():
    return {"paths": {f"/{n}": {"get": {}, "post": {}} for n in SHOP}}


def test_the_model_of_an_application(org, client):
    base = f"/api/v1/projects/{org.project_id}/application-model"
    empty = client.get(base, headers=org.headers).json()
    assert (empty["domain"], empty["facts"], empty["risks"]) == ("unknown", [], [])
    with tenant_session(org.org_id) as db:
        run = new_run(db, org, config={"use_llm": False})
        discover(db, org, run, discovery(openapi=shop_api(), external_origins=["https://pay.example.net"]))
        model.refresh(db, run)
        row = model.get(db, org.project_id)
        assert (row.domain, row.domain_provenance) == ("ecommerce", "inferred") and row.purpose.startswith("Probably an online shop.")
        assert {p.key for p in model.risk_patterns(db, org.project_id)} >= {"overselling", "coupon_abuse"}
        facts = {f["key"]: f for f in row.facts}
        assert facts["role:admin"]["provenance"] == "observed" and facts["dependency:pay.example.net"]["basis"]
        typical = [r for r in rows(db, org).values() if r.key.startswith("domain:")]
        assert typical and all(r.provenance == "inferred" and r.status == "proposed" and not rules.is_binding(r) for r in typical)
        before = row.facts
        model.refresh(db, run)
        assert row.facts == before

    assert client.patch(base, json={"domain": "zoo"}, headers=org.headers).status_code == 422
    changed = client.patch(base, json={"domain": "booking", "purpose": "Rents out gadgets."}, headers=org.headers).json()
    assert (changed["domain"], changed["domain_provenance"], changed["purpose"]) == ("booking", "user_specified", "Rents out gadgets.")
    assert client.delete(f"{base}/facts/role:admin", headers=org.headers).status_code == 200
    with tenant_session(org.org_id) as db:
        run = new_run(db, org, config={"use_llm": False})
        model.refresh(db, run)
        row = model.get(db, org.project_id)
        assert row.domain == "booking" and row.purpose == "Rents out gadgets."
        assert next(f for f in row.facts if f["key"] == "role:admin")["rejected"]
        # The suggestions of the wrong kind have gone.
        assert all(r.status == "outdated" for r in rows(db, org).values() if r.key.startswith("domain:ecommerce"))


def test_an_unclear_application_gets_no_risks_and_no_rules(org):
    with tenant_session(org.org_id) as db:
        run = new_run(db, org, config={"use_llm": False})
        discover(db, org, run)
        model.refresh(db, run)
        assert model.get(db, org.project_id).domain == "unknown" and model.risk_patterns(db, org.project_id) == []
        assert not [r for r in rows(db, org).values() if r.provenance == "inferred"]


def test_the_purpose_is_asked_once_for_unchanged_content(org, monkeypatch):
    from omniqa.agents import runner
    from omniqa.agents.contracts import APPLICATION_PURPOSE

    asked = []

    def answer(db, contract, context, **kw):
        asked.append(context)
        assert contract is APPLICATION_PURPOSE and set(context) <= set(contract.context)
        return contract.output(purpose="Members keep a list of gadgets.")

    monkeypatch.setattr(runner, "available", lambda: True)
    monkeypatch.setattr(runner, "run_agent", answer)
    with tenant_session(org.org_id) as db:
        run = new_run(db, org)
        discover(db, org, run)
        model.refresh(db, run)
        model.refresh(db, new_run(db, org))
        row = model.get(db, org.project_id)
        assert row.purpose == "Members keep a list of gadgets." and len(asked) == 1
        assert next(f for f in row.facts if f["kind"] == "purpose")["provenance"] == "inferred"


def test_an_annotation_that_a_finding_is_intended_reaches_the_verifier(org, client):
    from omniqa.modules.defect_intelligence.verify import intended

    base = f"/api/v1/projects/{org.project_id}/annotations"
    with tenant_session(org.org_id) as db:
        f = m.Finding(organization_id=org.org_id, project_id=org.project_id, key="f", evidence_level="deterministic", title="Gadget without price",
                      classification="confirmed_bug", severity="high", confidence="high")
        db.add(f)
        db.flush()
        finding = f.id
    made = client.post(base, json={"kind": "intended", "text": "A free gadget has no price.", "finding_id": finding}, headers=org.headers)
    assert made.status_code == 201
    with tenant_session(org.org_id) as db:
        check = intended(db.get(m.Finding, finding), list(db.scalars(select(m.Annotation))))
        assert check.passed is False and "free gadget" in check.detail
    assert client.get(f"{base}?finding_id={finding}", headers=org.headers).json()["items"][0]["id"] == made.json()["id"]
    assert client.patch(f"{base}/{made.json()['id']}", json={"kind": "note"}, headers=org.headers).json()["kind"] == "note"
    assert client.delete(f"{base}/{made.json()['id']}", headers=org.headers).status_code == 204
