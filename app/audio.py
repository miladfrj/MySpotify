import asyncio
import hashlib
import re
import unicodedata
from pathlib import Path
from typing import Protocol

from mutagen import File, MutagenError
from rapidfuzz import fuzz
from sqlalchemy import select

from app.database import AudioFile, Database, Track
from app.errors import ArchiveError

EXTENSIONS = {".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac", ".aiff", ".wma"}
TRANSLATION = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ـ": "", "\u200c": " "})


def normalize(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold()).translate(TRANSLATION)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.sub(r"[^\w]+|_", " ", value).split())


class MusicSourceAdapter(Protocol):
    async def scan(self) -> list[AudioFile]:
        """Return files the operator has authorized for archiving."""
        ...


class ExperimentalVkmusicAdapter:
    async def scan(self) -> list[AudioFile]:
        raise ArchiveError("منبع آزمایشی موسیقی غیرفعال است.")


def file_digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class LocalAdapter:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def scan_files(self) -> list[AudioFile]:
        found = []
        if not self.root.is_dir():
            raise ArchiveError("پوشه فایل‌های صوتی پیدا نشد.")
        for path in sorted(self.root.rglob("*")):
            if path.suffix.lower() not in EXTENSIONS or not path.is_file():
                continue
            if not path.resolve().is_relative_to(self.root):
                continue
            try:
                audio = File(path, easy=True)
                if not audio or not audio.info or not audio.tags:
                    continue
                title = (audio.tags.get("title") or [""])[0]
                artist = (audio.tags.get("artist") or [""])[0]
                if not title or not artist:
                    continue
                found.append(
                    AudioFile(
                        digest=file_digest(path),
                        path=str(path.relative_to(self.root)),
                        title=title,
                        artist=artist,
                        duration_ms=round(audio.info.length * 1000),
                    )
                )
            except (MutagenError, OSError, AttributeError):
                continue
        return found

    async def scan(self) -> list[AudioFile]:
        return await asyncio.to_thread(self.scan_files)


async def index_audio(db: Database, adapter: MusicSourceAdapter) -> int:
    found = {row.digest: row for row in await adapter.scan()}
    async with db.sessions.begin() as session:
        for previous in await session.scalars(select(AudioFile)):
            current = found.pop(previous.digest, None)
            if current is None:
                await session.delete(previous)
            else:
                previous.path = current.path
        session.add_all(found.values())
    async with db.sessions() as session:
        return len((await session.scalars(select(AudioFile.digest))).all())


def match(track: Track, files: list[AudioFile], threshold: float, margin: float):
    title, artist = normalize(track.title), normalize(track.artist)
    if not title or not artist or not track.duration_ms:
        return None, False
    candidates = []
    for row in files:
        delta = abs(track.duration_ms - row.duration_ms)
        if delta > 5000:
            continue
        title_score = fuzz.ratio(title, normalize(row.title))
        artist_score = fuzz.ratio(artist, normalize(row.artist))
        if min(title_score, artist_score) < max(65, threshold - 20):
            continue
        score = 0.55 * title_score + 0.35 * artist_score + 0.10 * (100 - delta / 50)
        candidates.append((score, row))
    candidates.sort(key=lambda result: result[0], reverse=True)
    if not candidates or candidates[0][0] < threshold:
        return None, False
    if len(candidates) > 1 and candidates[0][0] - candidates[1][0] < margin:
        return None, True
    return candidates[0][1], False
