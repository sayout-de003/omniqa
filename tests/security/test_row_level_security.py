import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import ProgrammingError

from omniqa.core.tenancy import app_engine, tenant_session
from omniqa.db import models as m


def test_a_tenant_sees_only_its_own_rows(make_org):
    a, b = make_org(), make_org()
    with tenant_session(a.org_id) as db:
        assert set(db.scalars(select(m.Project.id))) == {a.project_id}
        assert set(db.scalars(select(m.Organization.id))) == {a.org_id}
        assert db.get(m.Project, b.project_id) is None


def test_scope_survives_a_commit(make_org):
    a = make_org()
    with tenant_session(a.org_id) as db:
        db.commit()
        assert db.scalars(select(m.Project.id)).all() == [a.project_id]


def test_writing_into_another_tenant_is_rejected(make_org):
    a, b = make_org(), make_org()
    with pytest.raises(ProgrammingError, match="row-level security"), tenant_session(a.org_id) as db:
        db.add(m.Workspace(organization_id=b.org_id, name="intruder"))


def test_no_scope_means_no_rows(make_org):
    make_org()
    with app_engine().connect() as c:
        assert c.execute(text("select count(*) from projects")).scalar() == 0


def test_every_table_with_an_organization_has_a_policy(database):
    with app_engine().connect() as c:
        missing = c.execute(text("""
            select c.table_name from information_schema.columns c join pg_class p on p.relname = c.table_name
            where c.column_name = 'organization_id' and c.table_schema = 'public'
              and not (p.relrowsecurity and p.relforcerowsecurity)""")).all()
    assert missing == []


def test_audit_log_is_append_only_and_password_hashes_are_unreadable(make_org):
    a = make_org()
    for sql in ("delete from audit_events", "update audit_events set action = 'x'", "select password_hash from users"):
        with pytest.raises(ProgrammingError, match="permission denied"), tenant_session(a.org_id) as db:
            db.execute(text(sql))
