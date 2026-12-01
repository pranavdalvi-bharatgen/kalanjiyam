"""add storage_used_bytes to users

Revision ID: c5d6e7f8a9b0
Revises: b4c5d6e7f8a9
Create Date: 2026-12-01
"""

import sqlalchemy as sa
from alembic import op

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "users",
        sa.Column(
            "storage_used_bytes",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
    )


def downgrade():
    op.drop_column("users", "storage_used_bytes")
