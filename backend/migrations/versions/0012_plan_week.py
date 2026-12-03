"""Week of the GP-wise plan ("Week" column of the GP sheet) – one new, empty column; filled by the next upload.

Revision ID: 0012_plan_week
Revises: 0011_ticket_plan_changes
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_plan_week"
down_revision: str | None = "0011_ticket_plan_changes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if "plan_week" not in {c["name"] for c in insp.get_columns("gp_amc_plan")}:
        op.add_column("gp_amc_plan", sa.Column("plan_week", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("gp_amc_plan", "plan_week")
