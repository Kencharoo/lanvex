"""DNS block lists: domains a DNS filter blocks by the list's name

Revision ID: 0014
Revises: 0013
Create Date: 2026-11-30 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dns_block_lists",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("name", sa.String(64), nullable=False, unique=True),
        sa.Column("description", sa.String(200), server_default="", nullable=False),
        sa.Column("domains", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("updated_by", sa.String(150)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    # Names are compared without case: "Games" and "games" are one list.
    op.create_index("ix_dns_block_lists_lower_name", "dns_block_lists", [sa.text("lower(name)")], unique=True)


def downgrade() -> None:
    op.drop_index("ix_dns_block_lists_lower_name", table_name="dns_block_lists")
    op.drop_table("dns_block_lists")
