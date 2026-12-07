"""add per-contract overrides for the daily snapshot storage quota

Revision ID: c8e0a2b4d6f8
Revises: b7d9f1a3c5e7
Create Date: 2026-12-07 12:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c8e0a2b4d6f8"
down_revision: Union[str, None] = "b7d9f1a3c5e7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "contract_storage_quota_overrides",
        sa.Column("address", sa.String(length=255), nullable=False),
        # NULL = exempt from the quota.
        sa.Column("daily_bytes_limit", sa.BigInteger(), nullable=True),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=True,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint(
            "address", name="contract_storage_quota_overrides_pkey"
        ),
        sa.CheckConstraint(
            "daily_bytes_limit IS NULL OR daily_bytes_limit > 0",
            name="check_daily_bytes_limit_positive",
        ),
    )


def downgrade() -> None:
    op.drop_table("contract_storage_quota_overrides")
