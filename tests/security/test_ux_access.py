import json

import pytest
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from omniqa.modules.evidence.service import store
from omniqa.modules.ux.service import review_run
from omniqa_contracts.enums import EvidenceType
from omniqa_contracts.quality import UxCapture, UxElement

LINK = UxElement(ref="e1", tag="a", name="Click here", text="Click here", href="/x", box=(0, 0, 100, 40), interactive=True, landmark="main")


def reviewed(org):
    with tenant_session(org.org_id) as db:
        run = m.TestRun(organization_id=org.org_id, project_id=org.project_id, environment_id=org.environment_id, status="completed", config={"use_llm": False})
        db.add(run)
        db.flush()
        c = UxCapture(url="https://shop.example.com/a", route="/a", viewport=(1280, 800), title="Private title", headings=[(1, "A")], elements=[LINK], text_excerpt="A")
        store(db, project_id=org.project_id, run_id=run.id, type=EvidenceType.UX_CAPTURE, data=c.model_dump_json().encode(), mime_type="application/json")
        db.add(m.Walkthrough(organization_id=org.org_id, project_id=org.project_id, run_id=run.id, key="sign_up:/a", goal="Private goal", steps=[]))
        db.flush()
        assert review_run(db, run.id)
        return run.id


def test_another_tenants_review_answers_404(client, make_org):
    a, b = make_org(), make_org()
    mine, theirs = reviewed(a), reviewed(b)
    for path in (f"/projects/{b.project_id}/ux", f"/projects/{b.project_id}/ux?run_id={theirs}", f"/projects/{a.project_id}/ux?run_id={theirs}",
                 f"/projects/{b.project_id}/ux?run_id={mine}"):
        assert client.get("/api/v1" + path, headers=a.headers).status_code == 404, path
    own = client.get(f"/api/v1/projects/{a.project_id}/ux", headers=a.headers).json()
    assert own["run_id"] == mine and len(own["concerns"]) == 1 and len(own["walkthroughs"]) == 1


def test_a_run_of_another_project_of_the_same_tenant_is_not_shown(client, make_org):
    a = make_org()
    run_id = reviewed(a)
    with tenant_session(a.org_id) as db:
        other = m.Project(organization_id=a.org_id, workspace_id=a.workspace_id, name="Other")
        db.add(other)
        db.flush()
        other_id = other.id
    assert client.get(f"/api/v1/projects/{other_id}/ux?run_id={run_id}", headers=a.headers).status_code == 404
    assert "Private" not in json.dumps(client.get(f"/api/v1/projects/{other_id}/ux", headers=a.headers).json())


def test_a_review_cannot_be_run_across_tenants(make_org):
    from omniqa.core.errors import NotFound

    a, b = make_org(), make_org()
    theirs = reviewed(b)
    with tenant_session(a.org_id) as db, pytest.raises(NotFound):
        review_run(db, theirs)


def test_reading_needs_a_sign_in(client, make_org):
    a = make_org()
    assert client.get(f"/api/v1/projects/{a.project_id}/ux").status_code == 401
