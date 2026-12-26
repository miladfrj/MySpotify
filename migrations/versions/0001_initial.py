"""Initial archive schema."""

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "application_settings",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("value", sa.String(), nullable=False),
    )
    op.create_table(
        "playlists",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("snapshot", sa.String(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("updated", sa.String(), nullable=False),
    )
    op.create_table(
        "tracks",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("artist", sa.String(), nullable=False),
        sa.Column("album", sa.String(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("available", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "playlist_tracks",
        sa.Column("playlist", sa.String(), primary_key=True),
        sa.Column("track", sa.String(), primary_key=True),
        sa.Column("occurrence", sa.Integer(), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "telegram_topics",
        sa.Column("playlist", sa.String(), primary_key=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("thread", sa.Integer(), nullable=True, unique=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("summary", sa.Integer(), nullable=True),
        sa.Column("pinned", sa.Boolean(), nullable=False),
    )
    op.create_table(
        "telegram_messages",
        sa.Column("playlist", sa.String(), primary_key=True),
        sa.Column("thread", sa.Integer(), primary_key=True),
        sa.Column("item", sa.String(), primary_key=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("message", sa.Integer(), nullable=True),
        sa.Column("track_key", sa.String(), nullable=True),
    )
    op.create_table(
        "audio_files",
        sa.Column("digest", sa.String(), primary_key=True),
        sa.Column("path", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("artist", sa.String(), nullable=False),
        sa.Column("duration_ms", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.String(), nullable=True),
    )
    op.create_table(
        "sync_jobs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("started", sa.String(), nullable=False),
        sa.Column("finished", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("total", sa.Integer(), nullable=False),
        sa.Column("done", sa.Integer(), nullable=False),
    )
    op.create_table(
        "failed_tasks",
        sa.Column("key", sa.String(), primary_key=True),
        sa.Column("detail", sa.String(), nullable=False),
        sa.Column("updated", sa.String(), nullable=False),
    )
    op.create_index("ix_playlists_source", "playlists", ["source"])


def downgrade() -> None:
    op.drop_index("ix_playlists_source", table_name="playlists")
    op.drop_table("failed_tasks")
    op.drop_table("sync_jobs")
    op.drop_table("audio_files")
    op.drop_table("telegram_messages")
    op.drop_table("telegram_topics")
    op.drop_table("playlist_tracks")
    op.drop_table("tracks")
    op.drop_table("playlists")
    op.drop_table("application_settings")
