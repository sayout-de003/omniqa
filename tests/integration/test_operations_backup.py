"""A backup is restored into a new database and compared. Needs pg_dump and pg_restore of the server's major version."""

import hashlib
import os
import uuid

import psycopg
import pytest
from omniqa.core.config import get_settings
from omniqa.core.crypto import decrypt, encrypt
from omniqa.core.storage import get_storage
from omniqa.core.tenancy import system_session
from omniqa.db import models as m
from omniqa.ops import backup as b

SECRET = "p4ssword-of-the-tested-app"  # noqa: S105


@pytest.fixture
def data(make_org):
    o = make_org()
    content = os.urandom(3000)
    key = f"{o.org_id}/{uuid.uuid4()}"
    get_storage().put(key, content, "image/png")
    with system_session() as db:
        repo = m.Integration(organization_id=o.org_id, kind="gitlab", name="x")
        db.add(repo)
        db.flush()
        repo.secret = encrypt(o.org_id, f"integration:{repo.id}", SECRET)
        db.add(m.EvidenceAsset(organization_id=o.org_id, project_id=o.project_id, type="screenshot", storage_key=key,
                               sha256=hashlib.sha256(content).hexdigest(), mime_type="image/png", size=len(content)))
        o.integration_id = repo.id
    o.key, o.content = key, content
    return o


@pytest.fixture
def empty(database, tmp_path, monkeypatch):
    """Switches the settings to a new, empty database and object store."""
    source = os.environ["OMNIQA_DATABASE_URL_OWNER"]
    admin = source.replace("+psycopg", "")
    name = f"omniqa_restore_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'create database "{name}"')

    def switch():
        monkeypatch.setenv("OMNIQA_DATABASE_URL_OWNER", source.rsplit("/", 1)[0] + "/" + name)
        monkeypatch.setenv("OMNIQA_STORAGE_PATH", str(tmp_path / "restored"))
        get_settings.cache_clear()
        get_storage.cache_clear()
        return admin.rsplit("/", 1)[0] + "/" + name

    yield switch
    monkeypatch.undo()
    get_settings.cache_clear()
    get_storage.cache_clear()
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f'drop database "{name}" with (force)')


def test_backup_and_restore(data, empty, tmp_path, capsys):
    (tmp_path / "backups").mkdir()
    where = ["--target", str(tmp_path / "backups")]
    # Other tests of this worker share the database and leave rows whose objects were never stored.
    with system_session() as db:
        for e in db.query(m.EvidenceAsset).all():
            try:
                get_storage().get(e.storage_key)
            except Exception:
                db.delete(e)
    assert b.main(["create", *where]) == 0, capsys.readouterr().out
    assert b.main(["verify", *where]) == 0, capsys.readouterr().out
    assert b.main(["restore", *where]) == 1 and "not empty" in capsys.readouterr().out

    dsn = empty()
    assert b.main(["restore", *where]) == 0, capsys.readouterr().out
    assert get_storage().get(data.key) == data.content
    with psycopg.connect(dsn) as c:
        secret = c.execute("select secret from integrations where id = %s", [data.integration_id]).fetchone()[0]
        assert decrypt(data.org_id, f"integration:{data.integration_id}", secret) == SECRET
        assert c.execute("select 1 from alembic_version").fetchone()
        # The application's role sees nothing without an organization, exactly as before.
        c.execute("set role omniqa_app")
        assert c.execute("select count(*) from projects").fetchone()[0] == 0
        c.execute("select set_config('app.org_id', %s, true)", [data.org_id])
        assert c.execute("select count(*) from projects").fetchone()[0] == 1


def test_a_wrong_key_changes_nothing(data, empty, tmp_path, monkeypatch, capsys):
    (tmp_path / "backups").mkdir()
    where = ["--target", str(tmp_path / "backups")]
    b.main(["create", *where])
    dsn = empty()
    monkeypatch.setenv("OMNIQA_MASTER_KEY", "another-key-" + "y" * 40)
    get_settings.cache_clear()
    assert b.main(["restore", *where]) == 1 and "master key" in capsys.readouterr().out
    with psycopg.connect(dsn) as c:
        assert c.execute("select count(*) from pg_tables where schemaname = 'public'").fetchone()[0] == 0
