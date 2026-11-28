"""source.status 'deferred': shops left out for now, kept with the reason

Revision ID: 0015
Revises: 0014
Create Date: 2026-11-28 21:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # widened, not narrowed: every existing status stays valid
    op.drop_constraint("source_status", "source", type_="check")
    op.create_check_constraint(
        "source_status", "source", "status IN ('active','paused','disabled','deferred')"
    )


def downgrade() -> None:
    op.execute("UPDATE source SET status = 'disabled' WHERE status = 'deferred'")
    op.drop_constraint("source_status", "source", type_="check")
    op.create_check_constraint(
        "source_status", "source", "status IN ('active','paused','disabled')"
    )
