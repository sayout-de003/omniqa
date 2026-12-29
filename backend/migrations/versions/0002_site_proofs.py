"""Proof that a site belongs to the organisation that tests it.

0001 builds a new database from the models, so there the table exists already. This is for databases made before it.
"""

import sqlalchemy as sa
from alembic import op
from omniqa.db.models import SiteProof

revision = "0002"
down_revision = "0001"


def upgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table("site_proofs"):
        return
    SiteProof.__table__.create(bind)
    op.execute("grant select, insert, update, delete on site_proofs to omniqa_app, omniqa_system")
    op.execute("alter table site_proofs enable row level security")
    op.execute("alter table site_proofs force row level security")
    op.execute("create policy tenant on site_proofs using (organization_id = current_setting('app.org_id', true)) "
               "with check (organization_id = current_setting('app.org_id', true))")


def downgrade() -> None:
    op.execute("drop table if exists site_proofs")
