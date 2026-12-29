"""Tests run in GitHub Actions, which provides PostgreSQL and Redis. Each xdist worker gets its own database."""

import os
import subprocess
from pathlib import Path

import psycopg
import pytest

ROOT = Path(__file__).parent.parent
ADMIN = os.environ.get("OMNIQA_TEST_ADMIN_URL", "postgresql://postgres:postgres@127.0.0.1:5432/postgres")
os.environ.update({
    "OMNIQA_ENV": "test", "OMNIQA_REQUIRE_SITE_PROOF": "false", "OMNIQA_MASTER_KEY": "test-master-key-" + "x" * 32,
    "OMNIQA_TOKEN_SIGNING_KEY": "test-signing-key-" + "x" * 32, "OMNIQA_CLOUD_WORKER_KEY": "test-worker-key-" + "x" * 32,
    "OMNIQA_REDIS_URL": os.environ.get("OMNIQA_REDIS_URL", "redis://127.0.0.1:6379/15"),
})


@pytest.fixture(scope="session")
def database(tmp_path_factory):
    name = "omniqa_test_" + os.environ.get("PYTEST_XDIST_WORKER", "main")
    with psycopg.connect(ADMIN, autocommit=True) as c:
        c.execute((ROOT / "scripts/db_roles.sql").read_text())
        c.execute(f'drop database if exists "{name}" with (force)')
        c.execute(f'create database "{name}"')
    host = ADMIN.split("@", 1)[1].rsplit("/", 1)[0]
    creds = ADMIN.split("://", 1)[1].split("@", 1)[0]
    os.environ["OMNIQA_DATABASE_URL_OWNER"] = f"postgresql+psycopg://{creds}@{host}/{name}"
    os.environ["OMNIQA_DATABASE_URL_APP"] = f"postgresql+psycopg://omniqa_app:omniqa_app@{host}/{name}"
    os.environ["OMNIQA_DATABASE_URL_SYSTEM"] = f"postgresql+psycopg://omniqa_system:omniqa_system@{host}/{name}"
    os.environ["OMNIQA_STORAGE_PATH"] = str(tmp_path_factory.mktemp("objects"))
    from omniqa.core.config import get_settings

    get_settings.cache_clear()
    subprocess.run(["alembic", "-c", str(ROOT / "backend/alembic.ini"), "upgrade", "head"], check=True)


@pytest.fixture(scope="session")
def app(database):
    from omniqa.core.app import create_app

    return create_app()


@pytest.fixture
def client(app):
    from fastapi.testclient import TestClient

    with TestClient(app) as c:
        yield c


@pytest.fixture
def make_org(database):
    """make_org(role="owner") -> SimpleNamespace(org_id, user_id, project_id, environment_id, headers)."""
    from types import SimpleNamespace

    from omniqa.core.crypto import new_token
    from omniqa.core.ids import new_id
    from omniqa.core.permissions import DEFAULT_ROLES
    from omniqa.core.tenancy import system_session
    from omniqa.db import models as m

    def make(role: str = "owner"):
        token, hashed = new_token("oq")
        with system_session() as db:
            org = m.Organization(name="Acme", slug=new_id("acme"))
            user = m.User(email=f"{new_id('u')}@example.com", name="Test User")
            db.add_all([org, user])
            db.flush()
            roles = {k: m.Role(organization_id=org.id, key=k, name=k, permissions=sorted(p), built_in=True)
                     for k, p in DEFAULT_ROLES.items()}
            ws = m.Workspace(organization_id=org.id, name="Default")
            db.add_all([*roles.values(), ws, m.Subscription(organization_id=org.id, plan="growth")])
            db.flush()
            db.add(m.Membership(organization_id=org.id, user_id=user.id, role_id=roles[role].id))
            db.add(m.ApiKey(organization_id=org.id, name="test", token_hash=hashed, token_hint=token[-4:],
                            scopes=sorted(DEFAULT_ROLES[role]), created_by=user.id))
            project = m.Project(organization_id=org.id, workspace_id=ws.id, name="Shop")
            db.add(project)
            db.flush()
            env = m.Environment(organization_id=org.id, project_id=project.id, name="staging",
                                base_url="https://shop.example.com", allowed_hosts=["shop.example.com"], state="ready")
            db.add(env)
            db.flush()
            return SimpleNamespace(org_id=org.id, user_id=user.id, project_id=project.id, environment_id=env.id,
                                   workspace_id=ws.id, headers={"Authorization": f"Bearer {token}"})

    return make
