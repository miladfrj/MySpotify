import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zipfile import ZipFile

from sqlalchemy import select

from app.database import Database, Membership, Playlist, Track, utc_now
from app.errors import ArchiveError


def spotify_url(data: dict, kind: str) -> str:
    identifier = data.get("id")
    if isinstance(identifier, str) and identifier.isascii() and identifier.isalnum():
        return f"https://open.spotify.com/{kind}/{identifier}"
    return ""


def digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def artwork_url(playlist: dict) -> str:
    candidates = [playlist.get("artwork_url")]
    candidates.extend(image.get("url") for image in playlist.get("images") or [] if isinstance(image, dict))
    for candidate in candidates:
        if not isinstance(candidate, str) or len(candidate) > 1024:
            continue
        if any(character.isspace() or ord(character) < 32 for character in candidate):
            continue
        try:
            url = urlsplit(candidate)
            if url.scheme == "https" and url.hostname and not (url.username or url.password):
                return candidate
        except ValueError:
            continue
    return ""


def decode_track(item: dict | None, playlist: str, position: int) -> dict:
    item = item or {}
    data = item.get("item") or item.get("track") or item.get("episode") or item.get("localTrack") or {}
    if not isinstance(data, dict):
        data = {}
    kind = data.get("type", "episode" if item.get("episode") else "track")
    url = spotify_url(data, kind) if kind in {"track", "episode"} else ""
    uri = data.get("trackUri") or data.get("episodeUri")
    if not url and isinstance(uri, str):
        parts = uri.split(":")
        if len(parts) == 3 and parts[:2] == ["spotify", kind]:
            url = spotify_url({"id": parts[2]}, kind)
    artist = ", ".join(a["name"] for a in data.get("artists") or [] if a.get("name"))
    artist = artist or data.get("artistName") or (data.get("show") or {}).get("publisher") or ""
    title = data.get("name") or data.get("trackName") or data.get("episodeName") or "مورد در دسترس نیست"
    album = (data.get("album") or {}).get("name") or data.get("albumName") or ""
    duration = int(data.get("duration_ms") or 0)
    original = spotify_url(data.get("linked_from") or {}, "track")
    key = original or url
    if not key:
        key = "metadata:" + (
            digest(title, artist, album, duration)
            if data
            else digest(playlist, position, item.get("added_at"))
        )
    return {
        "key": key,
        "title": title,
        "artist": artist,
        "album": album,
        "duration_ms": duration,
        "url": original or url,
        "available": bool(data) and data.get("is_playable") is not False and not data.get("restrictions"),
    }


def read_export(path: Path, namespace: str) -> list[tuple[dict, list[dict]]]:
    if path.suffix.casefold() == ".zip":
        with ZipFile(path) as archive:
            parts = [
                member
                for member in archive.infolist()
                if not member.is_dir()
                and re.fullmatch(r"playlist\d*\.json", member.filename.rsplit("/", 1)[-1], re.IGNORECASE)
            ]
            if not parts:
                raise ArchiveError("فایل پلی‌لیست در بستهٔ اسپاتیفای پیدا نشد.")
            playlists = [
                entry
                for member in parts
                for entry in json.loads(archive.read(member).decode("utf-8-sig"))["playlists"]
            ]
    else:
        playlists = json.loads(path.read_text(encoding="utf-8-sig"))["playlists"]
    result = []
    identifiers = set()
    for entry in playlists:
        name = entry["name"]
        identifier = entry.get("id") or name
        key = f"import:{namespace}:{digest(identifier)}"
        if key in identifiers:
            raise ArchiveError("شناسه پلی‌لیست در فایل تکراری است. شناسه یکتا تعیین کنید.")
        identifiers.add(key)
        result.append(
            (
                {
                    "key": key,
                    "name": name,
                    "source": f"import:{namespace}",
                    "url": spotify_url(entry, "playlist"),
                    "artwork_url": artwork_url(entry),
                    "snapshot": digest(entry),
                },
                entry["items"],
            )
        )
    return result


async def store_playlist(db: Database, metadata: dict, items: list[dict]) -> None:
    async with db.sessions.begin() as session:
        await update_playlist(session, metadata, items)


async def update_playlist(session, metadata: dict, items: list[dict]) -> None:
    key = metadata["key"]
    await session.merge(Playlist(**metadata, active=True, updated=utc_now()))
    existing = {
        (row.track, row.occurrence): row
        for row in await session.scalars(select(Membership).where(Membership.playlist == key))
    }
    counts: Counter[str] = Counter()
    for position, item in enumerate(items, start=1):
        track = decode_track(item, key, position)
        track_key = track["key"]
        await session.merge(Track(**track))
        counts[track_key] += 1
        occurrence = counts[track_key]
        membership = existing.pop((track_key, occurrence), None)
        if membership is None:
            session.add(
                Membership(
                    playlist=key,
                    track=track_key,
                    occurrence=occurrence,
                    position=position,
                    active=True,
                )
            )
        else:
            membership.active = True
            membership.position = position
    for membership in existing.values():
        membership.active = False


async def retire_missing(session, source: str, seen: set[str]) -> int:
    retired = 0
    for row in await session.scalars(
        select(Playlist).where(Playlist.source == source, Playlist.active.is_(True))
    ):
        if row.key not in seen:
            row.active = False
            retired += 1
            for membership in await session.scalars(
                select(Membership).where(Membership.playlist == row.key, Membership.active.is_(True))
            ):
                membership.active = False
    return retired


async def import_export(db: Database, path: Path, namespace: str) -> int:
    values = read_export(path, namespace)
    async with db.sessions.begin() as session:
        for metadata, items in values:
            await update_playlist(session, metadata, items)
        await retire_missing(session, f"import:{namespace}", {metadata["key"] for metadata, _ in values})
    return len(values)
