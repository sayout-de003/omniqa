"""Questions of AI agents to the people of a project.

0001 builds a new database from the models, so there the table exists already. This is for databases made before it.
"""

import sqlalchemy as sa
from alembic import op
from omniqa.db.models import ProjectQuestion

revision = "0003"
down_revision = "0002"


def upgrade() -> None:
    bind = op.get_bind()
    if sa.inspect(bind).has_table("project_questions"):
        return
    ProjectQuestion.__table__.create(bind)
    op.execute("grant select, insert, update, delete on project_questions to omniqa_app, omniqa_system")
    op.execute("alter table project_questions enable row level security")
    op.execute("alter table project_questions force row level security")
    op.execute("create policy tenant on project_questions using (organization_id = current_setting('app.org_id', true)) "
               "with check (organization_id = current_setting('app.org_id', true))")


def downgrade() -> None:
    op.execute("drop table if exists project_questions")
