import asyncio
import logging
from collections import Counter

from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select

from app.audio import match
from app.database import (
    AudioFile,
    Database,
    Failure,
    Job,
    Membership,
    Playlist,
    Track,
    utc_now,
)
from app.errors import ArchiveError
from app.library import artwork_url, retire_missing, spotify_url, store_playlist
from app.spotify import Spotify
from app.telegram import MissingTopic, TelegramArchive

LOG = logging.getLogger(__name__)


def safe_error(error: Exception) -> str:
    if isinstance(error, ArchiveError):
        return str(error)
    if isinstance(error, TelegramBadRequest):
        return f"تلگرام: {error.message[:350]}"
    return f"خطای داخلی ({type(error).__name__})"


class Synchronizer:
    def __init__(self, db: Database, telegram: TelegramArchive, spotify: Spotify | None):
        self.db = db
        self.telegram = telegram
        self.spotify = spotify
        self.lock = asyncio.Lock()

    async def failure(self, key: str, error: Exception | None) -> None:
        async with self.db.sessions.begin() as session:
            previous = await session.get(Failure, key)
            if error is None:
                if previous:
                    await session.delete(previous)
            else:
                detail = safe_error(error)
                await session.merge(Failure(key=key, detail=detail, updated=utc_now()))
                LOG.warning("sync_failure key=%s error_type=%s", key, type(error).__name__)

    async def refresh(self, selected: str | None) -> tuple[set[str], bool]:
        if not self.spotify or (selected and not selected.startswith("spotify:")):
            return set(), False
        try:
            owner = await self.spotify.account_id()
            remote = await self.spotify.playlists()
        except Exception as error:  # noqa: BLE001 - source failure must preserve imported playlists
            await self.failure("spotify", error)
            return set(), True
        await self.failure("spotify", None)
        seen = set()
        failed = set()
        for item in remote:
            if (item.get("owner") or {}).get("id") != owner:
                continue
            url = spotify_url(item, "playlist")
            if not url:
                continue
            key = f"spotify:{item['id']}"
            seen.add(key)
            if selected and selected != key:
                continue
            try:
                await self.refresh_playlist(key, url, item)
            except Exception as error:  # noqa: BLE001 - isolate individual playlists
                failed.add(key)
                await self.failure(key, error)
        async with self.db.sessions.begin() as session:
            if selected is None:
                await retire_missing(session, "spotify", seen)
                for failure in await session.scalars(select(Failure).where(Failure.key.like("spotify:%"))):
                    if failure.key not in seen:
                        await session.delete(failure)
            elif selected not in seen:
                row = await session.get(Playlist, selected)
                if row:
                    row.active = False
                    for membership in await session.scalars(
                        select(Membership).where(Membership.playlist == selected)
                    ):
                        membership.active = False
        return failed, bool(failed)

    async def refresh_playlist(self, key: str, url: str, item: dict) -> None:
        snapshot = item.get("snapshot_id") or ""
        async with self.db.sessions() as session:
            previous = await session.get(Playlist, key)
        if previous and not previous.enabled:
            return
        if previous and previous.active and snapshot and previous.snapshot == snapshot:
            async with self.db.sessions.begin() as session:
                previous.name = item["name"]
                previous.url = url
                previous.artwork_url = artwork_url(item)
                await session.merge(previous)
            return
        rows = await self.spotify.items(item["id"])
        await store_playlist(
            self.db,
            {
                "key": key,
                "source": "spotify",
                "name": item["name"],
                "url": url,
                "artwork_url": artwork_url(item),
                "snapshot": snapshot,
            },
            rows,
        )

    async def publish(self, playlist: Playlist, audio_files: list[AudioFile]) -> None:
        async with self.db.sessions() as session:
            rows = (
                await session.execute(
                    select(Membership, Track)
                    .join(Track, Track.key == Membership.track)
                    .where(Membership.playlist == playlist.key)
                    .order_by(Membership.position)
                )
            ).all()
        active = [(membership, track) for membership, track in rows if membership.active]
        counts = Counter(track.key for _, track in active)
        topic = await self.telegram.topic(playlist)
        seen = set()
        audio_tracks = set()
        failures = []
        settings = self.telegram.settings
        for membership, track in active:
            if track.key in seen:
                continue
            seen.add(track.key)
            try:
                await self.telegram.post_track(topic, track, membership.position, counts[track.key])
                audio, ambiguous = match(
                    track,
                    audio_files,
                    settings.audio_threshold,
                    settings.audio_ambiguity_margin,
                )
                if ambiguous:
                    failures.append(f"تطبیق صوتی مبهم: {track.title[:100]}")
                if audio and audio.digest not in audio_tracks:
                    await self.telegram.post_audio(topic, track, audio)
                    audio_tracks.add(audio.digest)
            except MissingTopic:
                raise
            except Exception as error:  # noqa: BLE001 - isolate individual deliveries
                failures.append(safe_error(error))
        async with self.db.sessions.begin() as session:
            playlist.updated = utc_now()
            await session.merge(playlist)
        await self.telegram.summary(topic, playlist, len(active), len(rows) - len(active))
        if failures:
            raise ArchiveError(f"{len(failures)} مورد نیاز به بررسی دارد.\n" + "\n".join(failures[:3]))

    async def run(self, selected: str | None = None) -> str:
        if self.lock.locked():
            raise ArchiveError("همگام‌سازی در حال اجراست.")
        async with self.lock:
            async with self.db.sessions.begin() as session:
                job = Job(started=utc_now(), status="running")
                session.add(job)
            status = "partial"
            try:
                blocked, source_failed = await self.refresh(selected)
                async with self.db.sessions() as session:
                    query = select(Playlist).where(Playlist.active.is_(True), Playlist.enabled.is_(True))
                    if selected:
                        query = query.where(Playlist.key == selected)
                    playlists = (await session.scalars(query.order_by(Playlist.name))).all()
                    audio_files = list(await session.scalars(select(AudioFile)))
                job.total = len(playlists)
                await self.save_job(job)
                failed = int(source_failed)
                for playlist in playlists:
                    if playlist.key not in blocked:
                        try:
                            try:
                                await self.publish(playlist, audio_files)
                            except MissingTopic:
                                await self.telegram.reset_topic(playlist.key)
                                await self.publish(playlist, audio_files)
                            await self.failure(playlist.key, None)
                        except Exception as error:  # noqa: BLE001 - isolate individual topics
                            failed += 1
                            await self.failure(playlist.key, error)
                    job.done += 1
                    await self.save_job(job)
                status = "partial" if failed else "success"
                if not playlists and not failed:
                    return "هیچ پلی‌لیست فعالی پیدا نشد."
                return f"همگام‌سازی پایان یافت. پلی‌لیست‌های بررسی‌شده: {job.done}." + (
                    " خطاها را در بخش خطاهای اخیر بررسی کنید." if failed else ""
                )
            except asyncio.CancelledError:
                status = "interrupted"
                raise
            finally:
                job.status = status
                job.finished = utc_now()
                await self.save_job(job)

    async def save_job(self, job: Job) -> None:
        async with self.db.sessions.begin() as session:
            await session.merge(job)
