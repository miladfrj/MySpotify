"""Store optional playlist artwork references."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("playlists", sa.Column("artwork_url", sa.String(), server_default="", nullable=False))


def downgrade() -> None:
    op.drop_column("playlists", "artwork_url")
