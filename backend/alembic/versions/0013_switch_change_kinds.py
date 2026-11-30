"""switch changes of other kinds: VLANs created, renamed or deleted, and port descriptions

Revision ID: 0013
Revises: 0012
Create Date: 2026-11-30 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "switch_changes", sa.Column("kind", sa.String(16), server_default="port_vlans", nullable=False)
    )
    op.alter_column("switch_changes", "if_index", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    op.execute("DELETE FROM switch_changes WHERE kind <> 'port_vlans'")
    op.alter_column("switch_changes", "if_index", existing_type=sa.Integer(), nullable=False)
    op.drop_column("switch_changes", "kind")
