"""Hoto KM of a GP (GP sheet) – one new, empty column; filled by the next upload. Used for AMC fibre in the O&M e-mail.

Revision ID: 0013_hoto_km
Revises: 0012_plan_week
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_hoto_km"
down_revision: str | None = "0012_plan_week"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "hoto_km" not in {c["name"] for c in insp.get_columns("gps")}:
        op.add_column("gps", sa.Column("hoto_km", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("gps", "hoto_km")
