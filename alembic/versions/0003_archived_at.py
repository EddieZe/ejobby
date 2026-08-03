"""add jobs.archived_at for dead-letter triage

Revision ID: 0003
Revises: 0002
Create Date: 2026-08-02
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: Union[str, None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "jobs", sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index("ix_jobs_status_archived_at", "jobs", ["status", "archived_at"])


def downgrade() -> None:
    op.drop_index("ix_jobs_status_archived_at", table_name="jobs")
    op.drop_column("jobs", "archived_at")
