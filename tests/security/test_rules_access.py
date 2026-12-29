import pytest
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from sqlalchemy import select
from test_identity_access import add_member

QUESTION = {"text": "May an order be free?", "why": "The limit of the discount"}
PROPOSAL = {"definition": {"type": "statement"}, "statement": "Orders are never free.", "basis": "README"}
REVIEW = {"leaning": "unclear", "reason": "It did not fail again", "tried": ["Ran it again: it passed"], "confidence": "low"}
LIMIT = {"type": "limit", "entity": "ticket", "field": "seats", "maximum": 8}


@pytest.fixture
def filled(client, make_org):
    o = make_org()
    with tenant_session(o.org_id) as db:
        f = m.Finding(organization_id=o.org_id, project_id=o.project_id, key="f", evidence_level="deterministic", title="F", classification="confirmed_bug",
                      severity="high", confidence="high")
        feature = m.Feature(organization_id=o.org_id, project_id=o.project_id, key="area.ticket", name="Tickets")
        db.add_all([f, feature])
        db.flush()
        o.finding, o.feature = f.id, feature.id
    base = f"/api/v1/projects/{o.project_id}"
    o.rule = client.post(base + "/rules", json={"definition": LIMIT}, headers=o.headers).json()["id"]
    o.note = client.post(base + "/annotations", json={"kind": "note", "text": "a"}, headers=o.headers).json()["id"]
    o.finding_note = client.post(base + "/annotations", json={"kind": "intended", "text": "b", "finding_id": o.finding}, headers=o.headers).json()["id"]
    facts = client.post(base + "/application-model/facts", json={"kind": "goal", "text": "Sell tickets"}, headers=o.headers).json()["facts"]
    o.fact = facts[0]["key"]
    o.question = client.post(base + "/questions", json=QUESTION, headers=o.headers).json()["id"]
    return o


def calls(o, project_id=None):
    project = f"/projects/{project_id or o.project_id}"
    rule, model, notes = f"{project}/rules/{o.rule}", f"{project}/application-model", f"{project}/annotations"
    return [
        ("get", project + "/rules", None, "projects:read"), ("get", rule, None, "projects:read"),
        ("post", project + "/rules", {"definition": LIMIT | {"field": "rows"}}, "scenarios:write"),
        ("patch", rule, {"statement": "Changed."}, "scenarios:write"), ("post", rule + "/confirm", None, "scenarios:approve"),
        ("post", rule + "/reject", None, "scenarios:approve"), ("delete", rule, None, "scenarios:write"),
        ("post", project + "/rules/proposals", PROPOSAL, "scenarios:write"),
        ("get", project + "/questions", None, "projects:read"), ("post", project + "/questions", QUESTION | {"text": "Why?"}, "scenarios:write"),
        ("post", f"/questions/{o.question}/answer", {"answer": "No", "rule": "Orders cost something."}, "scenarios:approve"),
        ("post", f"/questions/{o.question}/skip", None, "scenarios:approve"), ("post", f"/findings/{o.finding}/reviews", REVIEW, "scenarios:write"),
        ("get", model, None, "projects:read"), ("patch", model, {"purpose": "x"}, "scenarios:write"),
        ("post", model + "/facts", {"kind": "role", "text": "x"}, "scenarios:write"), ("patch", f"{model}/facts/{o.fact}", {"text": "x"}, "scenarios:write"),
        ("delete", f"{model}/facts/{o.fact}", None, "scenarios:write"), ("get", notes, None, "projects:read"),
        ("post", notes, {"kind": "note", "text": "x"}, "scenarios:write"),
        ("post", notes, {"kind": "intended", "text": "x", "finding_id": o.finding}, "findings:write"),
        ("patch", f"{notes}/{o.note}", {"text": "x"}, "scenarios:write"), ("patch", f"{notes}/{o.finding_note}", {"text": "x"}, "findings:write"),
        ("delete", f"{notes}/{o.note}", None, "scenarios:write"), ("delete", f"{notes}/{o.finding_note}", None, "findings:write"),
    ]


def state(o):
    with tenant_session(o.org_id) as db:
        r = db.get(m.BusinessRule, o.rule)
        return (r.status, r.statement, sorted(db.scalars(select(m.Annotation.text))), db.scalar(select(m.ApplicationModel)).facts)


def test_another_tenant_sees_and_changes_nothing(client, make_org, filled):
    a, before = make_org(), state(filled)
    for method, path, body, _ in calls(filled):
        r = client.request(method, "/api/v1" + path, json=body, headers=a.headers)
        assert r.status_code == 404, (method, path, r.status_code)
    # Their ids under the caller's own project.
    base = f"/api/v1/projects/{a.project_id}"
    for method, path, body, _ in calls(filled, a.project_id):
        if filled.rule in path or filled.note in path or filled.finding_note in path or filled.fact in path or "finding_id" in (body or {}):
            r = client.request(method, "/api/v1" + path, json=body, headers=a.headers)
            assert r.status_code == 404, (method, path, r.status_code)
    assert client.post(base + "/rules", json={"definition": LIMIT, "feature_id": filled.feature}, headers=a.headers).status_code == 404
    assert client.post(base + "/annotations", json={"kind": "note", "text": "x", "feature_id": filled.feature}, headers=a.headers).status_code == 404
    assert client.get(base + "/rules", headers=a.headers).json()["items"] == []
    assert client.get(base + "/annotations", headers=a.headers).json()["items"] == []
    assert state(filled) == before


def test_records_of_another_project_of_the_same_organization(client, filled):
    with tenant_session(filled.org_id) as db:
        p = m.Project(organization_id=filled.org_id, workspace_id=filled.workspace_id, name="Other")
        db.add(p)
        db.flush()
        other = p.id
    base = f"/api/v1/projects/{other}"
    assert client.get(f"{base}/rules/{filled.rule}", headers=filled.headers).status_code == 404
    assert client.delete(f"{base}/annotations/{filled.note}", headers=filled.headers).status_code == 404
    body = {"kind": "intended", "text": "x", "finding_id": filled.finding}
    assert client.post(f"{base}/annotations", json=body, headers=filled.headers).status_code == 404


def test_roles_without_the_permission_are_refused(client, filled):
    for role, granted in DEFAULT_ROLES.items():
        _, headers = add_member(filled, role)
        for method, path, body, permission in calls(filled):
            if permission not in granted:
                assert client.request(method, "/api/v1" + path, json=body, headers=headers).status_code == 403, (role, method, path)


def test_a_decision_is_only_replaced_by_someone_who_may_decide(client, filled):
    _, headers = add_member(filled, "security_engineer")  # may write, may not approve
    path = f"/api/v1/projects/{filled.project_id}/rules/{filled.rule}"
    assert client.patch(path, json={"statement": "Changed."}, headers=headers).status_code == 403
    assert client.delete(path, headers=headers).status_code == 403
