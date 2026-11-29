"""source.discovered_at: when a source was last discovered (scheduled re-discovery)

Revision ID: 0017
Revises: 0016
Create Date: 2026-11-29 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("source", sa.Column("discovered_at", sa.DateTime(timezone=True), nullable=True))
    # sources discovered before: from the audit log, so scheduled re-discovery starts
    op.execute(
        """
        UPDATE source s SET discovered_at = a.last
        FROM (SELECT target, max(created_at) AS last FROM audit_log
              WHERE action = 'source.discover' GROUP BY target) a
        WHERE a.target = s.name
        """
    )


def downgrade() -> None:
    op.drop_column("source", "discovered_at")
