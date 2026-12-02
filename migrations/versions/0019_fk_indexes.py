"""Indexes on the references to offers and products that had none

The rebuild deletes every offer and product; for each deleted row PostgreSQL checks
the tables that reference it. measurement.offer_id had no index, so every one of a
million offer deletions read the whole measurement table (still holding the rows the
same transaction had just deleted): the rebuild never got past its first step.

IF NOT EXISTS: they can be created by hand first, without blocking writes:
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_measurement_offer_id ON measurement (offer_id);
(and the same for gold_label's offer_id and product_id)

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-02 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = (
    ("ix_measurement_offer_id", "measurement", "offer_id"),
    ("ix_gold_label_offer_id", "gold_label", "offer_id"),
    ("ix_gold_label_product_id", "gold_label", "product_id"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})")


def downgrade() -> None:
    for name, table, _ in INDEXES:
        op.drop_index(name, table_name=table)
