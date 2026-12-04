"""affiliate_clicks: print_id + user_agent (bot-filtered click logging)

Revision ID: a1c2e3f4b5d6
Revises: cafe5a17ce01
Create Date: 2026-12-03

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'a1c2e3f4b5d6'
down_revision: Union[str, None] = 'cafe5a17ce01'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("affiliate_clicks", sa.Column("print_id", sa.Integer(), nullable=True))
    op.add_column("affiliate_clicks", sa.Column("user_agent", sa.String(300), nullable=True))
    op.create_index("ix_affiliate_clicks_print_id", "affiliate_clicks", ["print_id"])


def downgrade() -> None:
    op.drop_index("ix_affiliate_clicks_print_id", table_name="affiliate_clicks")
    op.drop_column("affiliate_clicks", "user_agent")
    op.drop_column("affiliate_clicks", "print_id")
