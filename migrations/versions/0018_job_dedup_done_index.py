"""job: index finished jobs by dedup key (recently-done look-ups when queueing)

Every result batch queues the pages' images with "skip what was fetched in the last
year", a look-up of finished jobs by dedup_key. Only queued and running jobs had an
index on it, so each look-up read every finished job: with half a million of them a
result batch took longer than the node's 30 s timeout and results piled up on nodes.

IF NOT EXISTS: the index can be created by hand first, without blocking writes:
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_job_dedup_done ON job (dedup_key, finished_at)
WHERE status = 'done' AND dedup_key IS NOT NULL;

Revision ID: 0018
Revises: 0017
Create Date: 2026-11-29 22:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_job_dedup_done ON job (dedup_key, finished_at) "
        "WHERE status = 'done' AND dedup_key IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_index("ix_job_dedup_done", table_name="job")
