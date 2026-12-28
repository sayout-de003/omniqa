import pytest
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from test_identity_access import add_member

DATA = {"kind": "dataset", "name": "orders", "content": {"rows": [{"id": 1}]}}
START = {"start_command": ["python", "app.py"], "port": 8000}
SPEC = {"key": "a", "title": "A", "category": "ui", "adapter": "browser", "steps": [{"title": "Open", "do": {"action": "navigate", "url": "/"}}]}
TARGET = {"role": "button", "name": "A"}


@pytest.fixture
def filled(client, make_org):
    """An organisation with one record of every kind."""
    o = make_org()
    with tenant_session(o.org_id) as db:
        repo = m.Repository(organization_id=o.org_id, project_id=o.project_id, provider="git", full_name="https://git.example.com/a.git", state="ready")
        run = m.TestRun(organization_id=o.org_id, project_id=o.project_id, environment_id=o.environment_id, status="completed", config={})
        f = m.Finding(organization_id=o.org_id, project_id=o.project_id, key="f", evidence_level="deterministic", title="F", classification="confirmed_bug", severity="high", confidence="high")
        db.add_all([repo, run, f])
        db.flush()
        p = m.RepairProposal(organization_id=o.org_id, project_id=o.project_id, finding_id=f.id, repository_id=repo.id, base_commit="a" * 40, status="proposed",
                             strategy="", patch="x", author="u", warnings=[], suggested_test={"path": "tests/test_a.py", "content": "x\n", "explanation": "", "added": False})
        db.add(p)
        db.flush()
        o.repo, o.run, o.proposal = repo.id, run.id, p.id
    o.data = client.post(f"/api/v1/projects/{o.project_id}/test-data", json=DATA, headers=o.headers).json()["id"]
    o.scenario = client.post(f"/api/v1/projects/{o.project_id}/scenarios", json={"spec": SPEC}, headers=o.headers).json()["id"]
    with tenant_session(o.org_id) as db:
        s = m.MaintenanceSuggestion(organization_id=o.org_id, project_id=o.project_id, scenario_id=o.scenario, scenario_version=1, step_index=0, blocked_runs=2,
                                    old_target=TARGET, new_target=TARGET)
        db.add(s)
        db.flush()
        o.suggestion = s.id
    for path, body in ((f"/repositories/{o.repo}/start-configuration", START), (f"/environments/{o.environment_id}/reset-hook", {"url": "/reset"}),
                       (f"/projects/{o.project_id}/ownership-rules", {"text": "* @a"})):
        assert client.put("/api/v1" + path, json=body, headers=o.headers).status_code == 200
    return o


def calls(o):
    project, env, repo = f"/projects/{o.project_id}", f"/environments/{o.environment_id}", f"/repositories/{o.repo}/start-configuration"
    data, proposal, suggestion = f"/test-data/{o.data}", f"/repair-proposals/{o.proposal}", f"/maintenance-suggestions/{o.suggestion}"
    version = {"content": DATA["content"]}
    return [
        ("get", project + "/test-data", None, "projects:read"), ("post", project + "/test-data", DATA | {"name": "b"}, "scenarios:write"),
        ("post", project + "/test-data/preview", {"kind": "dataset", **version}, "scenarios:write"), ("get", data, None, "projects:read"),
        ("get", data + "/versions", None, "projects:read"), ("post", data + "/versions", version, "scenarios:write"), ("delete", data, None, "scenarios:write"),
        ("post", f"/scenarios/{o.scenario}/test-data-steps", {"dataset_id": o.data}, "scenarios:write"),
        ("get", env + "/reset-hook", None, "projects:read"), ("put", env + "/reset-hook", {"url": "/x"}, "environments:manage"),
        ("delete", env + "/reset-hook", None, "environments:manage"), ("post", env + "/reset-hook/approve", None, "runs:approve_sensitive"),
        ("post", env + "/reset", None, "runs:execute"), ("get", repo, None, "projects:read"), ("put", repo, START, "integrations:manage"),
        ("delete", repo, None, "integrations:manage"), ("post", proposal + "/suggest-test", None, "repairs:propose"),
        ("post", proposal + "/add-suggested-test", None, "repairs:propose"), ("get", project + "/maintenance-suggestions", None, "projects:read"),
        ("post", f"/test-runs/{o.run}/maintenance-suggestions", None, "scenarios:write"), ("post", suggestion + "/approve", {}, "scenarios:approve"),
        ("post", suggestion + "/reject", None, "scenarios:approve"), ("get", project + "/ownership-rules", None, "projects:read"),
        ("put", project + "/ownership-rules", {"text": ""}, "scenarios:write"), ("get", project + "/ownership", None, "projects:read"),
    ]


def test_another_tenants_records_answer_404(client, make_org, filled):
    a = make_org()
    for method, path, body, _ in calls(filled):
        r = client.request(method, "/api/v1" + path, json=body, headers=a.headers)
        assert r.status_code == 404, (method, path, r.status_code)
    # The other tenant's ids inside requests about our own records.
    own = client.post(f"/api/v1/projects/{a.project_id}/scenarios", json={"spec": SPEC}, headers=a.headers).json()["id"]
    assert client.post(f"/api/v1/scenarios/{own}/test-data-steps", json={"dataset_id": filled.data}, headers=a.headers).status_code == 404
    with tenant_session(a.org_id) as db:
        repo = m.Repository(organization_id=a.org_id, project_id=a.project_id, provider="git", full_name="https://git.example.com/a.git", state="ready")
        db.add(repo)
        db.flush()
        repo_id = repo.id
    body = START | {"accounts_environment_id": filled.environment_id}
    assert client.put(f"/api/v1/repositories/{repo_id}/start-configuration", json=body, headers=a.headers).status_code == 404


def test_roles_without_the_permission_are_refused(client, filled):
    for role, granted in DEFAULT_ROLES.items():
        _, headers = add_member(filled, role)
        for method, path, body, permission in calls(filled):
            if permission not in granted:
                assert client.request(method, "/api/v1" + path, json=body, headers=headers).status_code == 403, (role, method, path)
