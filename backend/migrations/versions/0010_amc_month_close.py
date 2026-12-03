"""AMC Conversion month close: the frozen month-wise Target / GP Ready / GP Achieved per state (app.analytics.amc_plan).

One new table only – no existing row or column changes.

Revision ID: 0010_amc_month_close
Revises: 0009_om_daily_mail
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_amc_month_close"
down_revision: str | None = "0009_om_daily_mail"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("amc_month_close"):
        op.create_table(
            "amc_month_close",
            sa.Column("month", sa.String(length=7), nullable=False),
            sa.Column("circle", sa.String(length=80), nullable=False),
            sa.Column("target", sa.Integer(), nullable=False),
            sa.Column("ready", sa.Integer(), nullable=False),
            sa.Column("achieved", sa.Integer(), nullable=False),
            sa.Column("data_as_of", sa.Date(), nullable=False),
            sa.Column("source_file", sa.String(length=255), nullable=False),
            sa.Column("frozen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.PrimaryKeyConstraint("month", "circle"),
        )


def downgrade() -> None:
    op.drop_table("amc_month_close")
