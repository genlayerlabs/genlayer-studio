"""Long, unique identifiers for new API keys. Preserve legacy prefixes."""

from alembic import op
import sqlalchemy as sa

revision = "d24fe23c91af"
down_revision = "c8e0a2b4d6f8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "api_keys", "key_prefix", existing_type=sa.String(8), type_=sa.String(20)
    )
    op.create_index(
        "api_keys_long_prefix_unique",
        "api_keys",
        ["key_prefix"],
        unique=True,
        postgresql_where=sa.text("length(key_prefix) > 8"),
    )


def downgrade() -> None:
    # Do not silently truncate identifiers that have already been issued.
    op.drop_index("api_keys_long_prefix_unique", table_name="api_keys")
    op.alter_column(
        "api_keys", "key_prefix", existing_type=sa.String(20), type_=sa.String(8)
    )
