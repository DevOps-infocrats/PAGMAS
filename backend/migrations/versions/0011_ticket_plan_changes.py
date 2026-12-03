"""Plan changes of whole-month tickets: which month a ticket was generated for, and the record of every approved change.

Two new tables only – no existing row or column changes.

Revision ID: 0011_ticket_plan_changes
Revises: 0010_amc_month_close
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_ticket_plan_changes"
down_revision: str | None = "0010_amc_month_close"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table("ticket_months"):
        op.create_table(
            "ticket_months",
            sa.Column("ticket_id", sa.Integer(), sa.ForeignKey("tickets.id", ondelete="CASCADE"), nullable=False),
            sa.Column("month", sa.String(length=7), nullable=False),
            sa.PrimaryKeyConstraint("ticket_id"),
        )
        op.create_index("ix_ticket_months_month", "ticket_months", ["month"])
    if not insp.has_table("ticket_plan_changes"):
        op.create_table(
            "ticket_plan_changes",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("month", sa.String(length=7), nullable=False),
            sa.Column("at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("actor_id", sa.Integer(), nullable=True),
            sa.Column("actor_name", sa.String(length=120), nullable=False),
            sa.Column("action", sa.String(length=12), nullable=False),
            sa.Column("gp_code", sa.String(length=40), nullable=False),
            sa.Column("gp_name", sa.String(length=160), nullable=True),
            sa.Column("from_ticket_id", sa.Integer(), nullable=True),
            sa.Column("to_ticket_id", sa.Integer(), nullable=True),
            sa.Column("old_date", sa.Date(), nullable=True),
            sa.Column("new_date", sa.Date(), nullable=True),
            sa.Column("unit_code", sa.String(length=40), nullable=True),
            sa.Column("snapshot", sa.Text(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
        )
        for c in ("month", "from_ticket_id", "to_ticket_id"):
            op.create_index(f"ix_ticket_plan_changes_{c}", "ticket_plan_changes", [c])


def downgrade() -> None:
    op.drop_table("ticket_plan_changes")
    op.drop_table("ticket_months")
