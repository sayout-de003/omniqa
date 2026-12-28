"""Initial schema and row-level security.

Until the first release this builds the schema from the models. From then on it must be frozen and every
change needs its own migration. The roles omniqa_app and omniqa_system are created by scripts/db_roles.sql.
"""

from alembic import op
from omniqa.db.models import APPEND_ONLY_TABLES, TENANT_TABLES, Base

revision = "0001"
down_revision = None


def upgrade() -> None:
    op.execute("create extension if not exists vector")
    Base.metadata.create_all(op.get_bind())
    op.execute("grant usage on schema public to omniqa_app, omniqa_system")
    op.execute("grant select, insert, update, delete on all tables in schema public to omniqa_app, omniqa_system")
    op.execute("grant usage on all sequences in schema public to omniqa_app, omniqa_system")

    for t in TENANT_TABLES:
        op.execute(f"alter table {t} enable row level security")
        op.execute(f"alter table {t} force row level security")
        op.execute(f"create policy tenant on {t} using (organization_id = current_setting('app.org_id', true)) "
                   f"with check (organization_id = current_setting('app.org_id', true))")
    op.execute("alter table organizations enable row level security")
    op.execute("alter table organizations force row level security")
    op.execute("create policy tenant on organizations using (id = current_setting('app.org_id', true))")
    # Account secrets are for the authentication code only. Tenant code may show who a member is.
    for t in ("user_sessions", "one_time_tokens", "user_mfa", "recovery_codes", "passkeys", "users"):
        op.execute(f"revoke all on {t} from omniqa_app")
    op.execute("grant select (id, email, name, created_at, disabled_at) on users to omniqa_app")
    for t in APPEND_ONLY_TABLES:
        op.execute(f"revoke update, delete on {t} from omniqa_app")


def downgrade() -> None:
    Base.metadata.drop_all(op.get_bind())
