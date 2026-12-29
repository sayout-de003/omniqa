"""What an AI agent leaves behind for people: proposed rules, questions and reviews. None of it decides anything."""

import pytest
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.business_rules import service as rules
from omniqa.modules.defect_intelligence.verify import verify

LIMIT = {"type": "limit", "entity": "order", "field": "discount", "maximum": 50}


@pytest.fixture
def agent(client, make_org):
    """The key that the OmniQA app gives to Claude Code."""
    o = make_org()
    scopes = ["projects:read", "projects:write", "environments:manage", "scenarios:write", "runs:execute", "reports:read"]
    token = client.post("/api/v1/api-keys", json={"name": "Claude", "scopes": scopes}, headers=o.headers).json()["token"]
    o.base, o.agent = f"/api/v1/projects/{o.project_id}", {"Authorization": f"Bearer {token}"}
    return o


def test_a_proposed_rule_is_used_but_does_not_bind(client, agent):
    url = agent.base + "/rules/proposals"
    body = {"definition": LIMIT, "basis": "docs/discounts.md", "source_refs": [{"path": "docs/discounts.md", "line_start": 3}]}
    first = client.post(url, json=body, headers=agent.agent)
    assert first.status_code == 201, first.text
    r = first.json()
    assert (r["provenance"], r["status"], r["decided_by"]) == ("inferred", "proposed", None) and r["source_refs"][0]["kind"] == "agent"
    again = client.post(url, json=body | {"basis": "Seen again"}, headers=agent.agent)
    assert again.status_code == 200 and again.json()["id"] == r["id"]
    with tenant_session(agent.org_id) as db:
        assert [x.id for x in rules.usable(db, agent.project_id)] == [r["id"]] and not rules.is_binding(db.get(m.BusinessRule, r["id"]))
    decide = f"{agent.base}/rules/{r['id']}"
    assert client.post(decide + "/confirm", headers=agent.agent).status_code == 403
    assert client.post(decide + "/reject", headers=agent.headers).status_code == 200
    refused = client.post(url, json=body, headers=agent.agent)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "rule_rejected"
    impossible = body | {"definition": LIMIT | {"minimum": 60}}
    assert client.post(url, json=impossible, headers=agent.agent).status_code == 422


def test_a_question_is_asked_once_and_its_answer_becomes_a_rule(client, agent):
    url, body = agent.base + "/questions", {"text": "May an order be free?", "why": "Limits of discounts", "options": ["Yes", "No"]}
    q = client.post(url, json=body, headers=agent.agent)
    assert q.status_code == 201 and q.json()["status"] == "open"
    at = f"/api/v1/questions/{q.json()['id']}"
    said = {"answer": "No, never", "rule": "An order is never free."}
    assert client.post(at + "/answer", json=said, headers=agent.agent).status_code == 403
    done = client.post(at + "/answer", json=said, headers=agent.headers).json()
    assert done["status"] == "answered" and client.post(at + "/skip", headers=agent.headers).status_code == 409
    rule = client.get(f"{agent.base}/rules/{done['rule_id']}", headers=agent.headers).json()
    assert (rule["statement"], rule["status"], rule["provenance"]) == ("An order is never free.", "confirmed", "user_specified")
    again = client.post(url, json=body | {"text": "  may an order be  FREE?"}, headers=agent.agent)
    assert again.status_code == 200 and again.json()["answer"] == "No, never"
    # The same sentence again uses the rule that exists.
    assert client.post(at + "/answer", json=said, headers=agent.headers).json()["rule_id"] == done["rule_id"]


def test_nobody_is_asked_too_much(client, agent):
    codes = [client.post(agent.base + "/questions", json={"text": f"Question {i}?"}, headers=agent.agent).status_code for i in range(21)]
    assert codes == [201] * 20 + [409]


def test_a_review_stands_beside_the_checks(client, agent):
    with tenant_session(agent.org_id) as db:
        run = m.TestRun(organization_id=agent.org_id, project_id=agent.project_id, environment_id=agent.environment_id, kind="full", trigger="manual")
        db.add(run)
        db.flush()
        f = m.Finding(organization_id=agent.org_id, project_id=agent.project_id, key="k", title="T", classification="potential_bug", severity="high",
                      confidence="medium", evidence_level="deterministic", last_run_id=run.id, verification={"verdict": "upheld", "checks": []})
        db.add(f)
        db.flush()
        finding = f.id
    url = f"/api/v1/findings/{finding}"
    body = {"leaning": "not_a_defect", "reason": "The account may not do this", "tried": ["Signed in as admin: it works"], "confidence": "high",
            "source_refs": [{"path": "app/orders.py", "line_start": 12}]}
    r = client.post(url + "/reviews", json=body, headers=agent.agent)
    assert r.status_code == 201, r.text
    f = r.json()
    assert (f["agent_leaning"], f["status"], f["verdict"], f["counts"]) == ("not_a_defect", "open", "upheld", True)
    for _ in range(6):
        client.post(url + "/reviews", json=body | {"leaning": "defect"}, headers=agent.agent)
    f = client.get(url, headers=agent.headers).json()
    assert f["agent_leaning"] == "defect" and len(f["verification"]["reviews"]) == 5
    with tenant_session(agent.org_id) as db:
        row = db.get(m.Finding, finding)
        verify(db, row)
        assert len(row.verification["reviews"]) == 5
    assert client.post(url + "/reviews", json=body | {"tried": []}, headers=agent.agent).status_code == 422
    assert client.post(url + "/dismiss", json={"reason": "Not a problem"}, headers=agent.agent).status_code == 403
