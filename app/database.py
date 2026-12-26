from datetime import UTC, datetime

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Base(DeclarativeBase):
    pass


class Setting(Base):
    __tablename__ = "application_settings"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[str]


class Playlist(Base):
    __tablename__ = "playlists"
    key: Mapped[str] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(index=True)
    name: Mapped[str]
    url: Mapped[str]
    artwork_url: Mapped[str] = mapped_column(default="")
    snapshot: Mapped[str]
    active: Mapped[bool] = mapped_column(default=True)
    enabled: Mapped[bool] = mapped_column(default=True)
    updated: Mapped[str]


class Track(Base):
    __tablename__ = "tracks"
    key: Mapped[str] = mapped_column(primary_key=True)
    title: Mapped[str]
    artist: Mapped[str]
    album: Mapped[str]
    duration_ms: Mapped[int]
    url: Mapped[str]
    available: Mapped[bool]


class Membership(Base):
    __tablename__ = "playlist_tracks"
    playlist: Mapped[str] = mapped_column(primary_key=True)
    track: Mapped[str] = mapped_column(primary_key=True)
    occurrence: Mapped[int] = mapped_column(primary_key=True)
    position: Mapped[int]
    active: Mapped[bool]


class Topic(Base):
    __tablename__ = "telegram_topics"
    playlist: Mapped[str] = mapped_column(primary_key=True)
    state: Mapped[str]
    thread: Mapped[int | None] = mapped_column(unique=True)
    name: Mapped[str]
    summary: Mapped[int | None]
    pinned: Mapped[bool] = mapped_column(default=False)


class Delivery(Base):
    __tablename__ = "telegram_messages"
    playlist: Mapped[str] = mapped_column(primary_key=True)
    thread: Mapped[int] = mapped_column(primary_key=True)
    item: Mapped[str] = mapped_column(primary_key=True)
    state: Mapped[str]
    message: Mapped[int | None]
    track_key: Mapped[str | None]


class AudioFile(Base):
    __tablename__ = "audio_files"
    digest: Mapped[str] = mapped_column(primary_key=True)
    path: Mapped[str]
    title: Mapped[str]
    artist: Mapped[str]
    duration_ms: Mapped[int]
    file_id: Mapped[str | None]


class Job(Base):
    __tablename__ = "sync_jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    started: Mapped[str]
    finished: Mapped[str | None]
    status: Mapped[str]
    total: Mapped[int] = mapped_column(default=0)
    done: Mapped[int] = mapped_column(default=0)


class Failure(Base):
    __tablename__ = "failed_tasks"
    key: Mapped[str] = mapped_column(primary_key=True)
    detail: Mapped[str]
    updated: Mapped[str]


class Database:
    def __init__(self, url: str) -> None:
        self.engine = create_async_engine(url)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        @event.listens_for(self.engine.sync_engine, "connect")
        def configure_sqlite(connection, _record):
            cursor = connection.cursor()
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

    async def get(self, key: str) -> str | None:
        async with self.sessions() as session:
            setting = await session.get(Setting, key)
            return setting.value if setting else None

    async def put(self, key: str, value: str) -> None:
        async with self.sessions.begin() as session:
            await session.merge(Setting(key=key, value=value))

    async def recover(self) -> None:
        async with self.sessions.begin() as session:
            for job in await session.scalars(select(Job).where(Job.status == "running")):
                job.status = "interrupted"
                job.finished = utc_now()
