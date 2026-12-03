"""Months with a status (OPERATIONAL / DOWN) per GP – one new, empty column; filled by the next upload.

Revision ID: 0014_up_months
Revises: 0013_hoto_km
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014_up_months"
down_revision: str | None = "0013_hoto_km"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "up_months" not in {c["name"] for c in insp.get_columns("gps")}:
        op.add_column("gps", sa.Column("up_months", sa.String(length=40), nullable=True))


def downgrade() -> None:
    op.drop_column("gps", "up_months")
