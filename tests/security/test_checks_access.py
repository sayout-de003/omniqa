import pytest
from omniqa.core.permissions import DEFAULT_ROLES
from omniqa.core.tenancy import tenant_session
from omniqa.db import models as m
from sqlalchemy import select
from test_identity_access import add_member

DSN = {"url": "postgresql://u:p@db.example.com/shop"}
LIMITS = {"max_users": 5, "max_requests_per_second": 5, "max_seconds": 10, "authorization_confirmed": True}


def test_another_tenants_checks_answer_404(client, make_org):
    a, b = make_org(), make_org()
    client.put(f"/api/v1/environments/{b.environment_id}/database", json=DSN, headers=b.headers)
    env, project = f"/environments/{b.environment_id}", f"/projects/{b.project_id}"
    for method, path, body in [
        ("get", f"{project}/checks", None), ("patch", f"{project}/checks", {"enabled": []}),
        ("post", f"{project}/checks/run", {"environment_id": b.environment_id, "checks": ["database"]}),
        ("get", f"{env}/database", None), ("put", f"{env}/database", DSN), ("delete", f"{env}/database", None),
        ("get", f"{env}/load-approval", None), ("put", f"{env}/load-approval", LIMITS),
        ("delete", f"{env}/load-approval", None), ("get", "/test-runs/run_missing/checks", None),
        # The other tenant's environment inside a request about our own project.
        ("post", f"/projects/{a.project_id}/checks/run", {"environment_id": b.environment_id, "checks": ["database"]}),
        ("get", f"/projects/{a.project_id}/checks?environment_id={b.environment_id}", None),
    ]:
        r = client.request(method, "/api/v1" + path, json=body, headers=a.headers)
        assert r.status_code == 404, (method, path, r.status_code)
    with tenant_session(a.org_id) as db:
        assert db.scalars(select(m.DatabaseConnection)).all() == []
    with tenant_session(b.org_id) as db:
        assert len(db.scalars(select(m.DatabaseConnection)).all()) == 1


@pytest.mark.parametrize(("method", "path", "body", "permission"), [
    ("put", "/environments/{e}/database", DSN, "credentials:manage"),
    ("delete", "/environments/{e}/database", None, "credentials:manage"),
    ("put", "/environments/{e}/load-approval", LIMITS, "runs:approve_sensitive"),
    ("delete", "/environments/{e}/load-approval", None, "runs:execute"),
    ("patch", "/projects/{p}/checks", {"enabled": ["rules"]}, "projects:write"),
    ("patch", "/projects/{p}/checks", {"share_dependencies": True}, "security:manage"),
    ("post", "/projects/{p}/checks/run", {"environment_id": "{e}", "checks": ["rules"]}, "runs:execute")])
def test_roles_without_the_permission_are_refused(client, make_org, method, path, body, permission):
    o = make_org()
    roles = [r for r, granted in DEFAULT_ROLES.items() if permission not in granted]
    assert "viewer" in roles
    for role in roles:
        _, headers = add_member(o, role)
        url = "/api/v1" + path.format(e=o.environment_id, p=o.project_id)
        sent = {**body, "environment_id": o.environment_id} if body and "environment_id" in body else body
        assert client.request(method, url, json=sent, headers=headers).status_code == 403, role
