import pytest
from omniqa.core.errors import Unavailable
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from sqlalchemy import select
from test_identity_access import add_member


@pytest.fixture(autouse=True)
def offline(database, monkeypatch):
    def call(*_a, **_k):
        raise Unavailable("offline")

    monkeypatch.setattr("omniqa.workflows.client.call", call)


def body(o, **kw):
    return {"environment_id": o.environment_id, "objective": "Look around"} | kw


def mission_of(client, o):
    r = client.post(f"/api/v1/projects/{o.project_id}/missions", json=body(o), headers=o.headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_another_tenants_missions_answer_404(client, make_org):
    a, b = make_org(), make_org()
    theirs, own = mission_of(client, b), mission_of(client, a)
    with tenant_session(b.org_id) as db:
        feature = m.Feature(organization_id=b.org_id, project_id=b.project_id, key="area.x", name="X")
        finding = m.Finding(organization_id=b.org_id, project_id=b.project_id, key="k", title="T", classification="confirmed_bug",
                            severity="high", confidence="high", evidence_level="reproduced")
        db.add_all([feature, finding])
        db.flush()
        feature_id, finding_id = feature.id, finding.id
    for method, path, sent in [
        ("get", f"/missions/{theirs}", None), ("post", f"/missions/{theirs}/stop", None),
        ("post", f"/missions/{theirs}/annotations", {"text": "x"}), ("post", f"/missions/{theirs}/hypotheses", {"text": "Save it twice"}),
        ("get", f"/projects/{b.project_id}/missions", None), ("post", f"/projects/{b.project_id}/missions", body(b)),
        # Records of the other tenant inside a request about our own project.
        ("post", f"/projects/{a.project_id}/missions", body(b)),
        ("post", f"/projects/{a.project_id}/missions", body(a, feature_ids=[feature_id])),
        ("post", f"/missions/{own}/annotations", {"text": "x", "feature_id": feature_id}),
        ("post", f"/missions/{own}/annotations", {"text": "x", "finding_id": finding_id}),
        ("post", f"/missions/{own}/hypotheses", {"text": "Save it twice", "feature_id": feature_id}),
    ]:
        r = client.request(method, "/api/v1" + path, json=sent, headers=a.headers)
        assert r.status_code == 404, (method, path, r.status_code)
    with tenant_session(b.org_id) as db:
        assert db.get(m.Mission, theirs).status == "planned"
        assert db.scalars(select(m.Annotation)).all() == [] and db.scalars(select(m.MissionHypothesis)).all() == []


@pytest.mark.parametrize(("path", "sent", "permission"), [
    ("/projects/{p}/missions", {"objective": "Look around"}, "runs:execute"), ("/missions/{m}/stop", None, "runs:execute"),
    ("/missions/{m}/hypotheses", {"text": "Save it twice"}, "runs:execute"), ("/missions/{m}/annotations", {"text": "x"}, "findings:write")])
def test_roles_without_the_permission_are_refused(client, make_org, path, sent, permission):
    o = make_org()
    id_ = mission_of(client, o)
    if sent and "objective" in sent:
        sent = body(o)
    roles = [r for r, granted in DEFAULT_ROLES.items() if permission not in granted]
    assert "viewer" in roles
    for role in roles:
        _, headers = add_member(o, role)
        r = client.post("/api/v1" + path.format(p=o.project_id, m=id_), json=sent, headers=headers)
        assert r.status_code == 403, role


def test_intrusive_tests_need_their_own_permission(client, make_org):
    o = make_org()
    roles = [r for r, granted in DEFAULT_ROLES.items() if "runs:execute" in granted and not {"security:manage", "runs:approve_sensitive"} & set(granted)]
    for role in roles:
        _, headers = add_member(o, role)
        sent = body(o, config={"allow_security_active": True})
        assert client.post(f"/api/v1/projects/{o.project_id}/missions", json=sent, headers=headers).status_code == 403, role
