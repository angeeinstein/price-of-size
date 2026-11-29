"""offer.image_url: the page's main product image, so thumbnails can be fetched later

Revision ID: 0016
Revises: 0015
Create Date: 2026-11-29 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("offer", sa.Column("image_url", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("offer", "image_url")
