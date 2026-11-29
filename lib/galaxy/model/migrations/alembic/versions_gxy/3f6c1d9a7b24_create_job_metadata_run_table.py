"""create job_metadata_run table

Revision ID: 3f6c1d9a7b24
Revises: b9467a8c12de
Create Date: 2026-11-29 10:00:00.000000

"""

import sqlalchemy as sa

from galaxy.model.migrations.util import (
    create_table,
    drop_table,
)

# revision identifiers, used by Alembic.
revision = "3f6c1d9a7b24"
down_revision = "b9467a8c12de"
branch_labels = None
depends_on = None

table_name = "job_metadata_run"


def upgrade():
    create_table(
        table_name,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("create_time", sa.DateTime, nullable=True),
        sa.Column("update_time", sa.DateTime, nullable=True),
        sa.Column("job_id", sa.Integer, sa.ForeignKey("job.id"), index=True, nullable=False),
        sa.Column("state", sa.String(32), index=True, nullable=False),
        sa.Column("interruptions", sa.Integer, nullable=False),
        sa.Column("duplicate_deliveries", sa.Integer, nullable=False),
        sa.Column("attempt", sa.String(32), nullable=True),
        sa.Column("worker", sa.String(255), nullable=True),
        sa.Column("time_limit", sa.Integer, nullable=True),
        sa.Column("error", sa.TEXT, nullable=True),
        sa.Column("admin_detail", sa.TEXT, nullable=True),
    )


def downgrade():
    drop_table(table_name)
