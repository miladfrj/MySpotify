import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import httpx
import pytest
import pytest_asyncio
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import SendMessage
from cryptography.fernet import Fernet
from sqlalchemy import select

from app.audio import match, normalize
from app.config import Settings
from app.control import AdminOnly
from app.database import AudioFile, Base, Database, Delivery, Job, Membership, Playlist, Topic, Track
from app.errors import UncertainDelivery
from app.library import import_export
from app.spotify import API, Spotify
from app.sync import Synchronizer
from app.telegram import TelegramArchive


@pytest_asyncio.fixture
async def db(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite3'}")
    async with database.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield database
    await database.engine.dispose()


def config(**kwargs):
    return Settings(_env_file=None, telegram_group_id=-100111, telegram_admin_ids="7", **kwargs)


def item(identifier, title="آهنگ"):
    return {
        "track": {
            "id": identifier,
            "name": title,
            "duration_ms": 180_000,
            "artists": [{"name": "علي كريمي"}],
            "album": {"name": "آلبوم"},
        }
    }


@pytest.mark.asyncio
async def test_spotify_pagination_and_refresh(db):
    key = Fernet.generate_key()
    await db.put(
        "spotify_token",
        Fernet(key)
        .encrypt(
            json.dumps(
                {
                    "access_token": "old",
                    "refresh_token": "refresh",
                    "expires_at": 0,
                }
            ).encode()
        )
        .decode(),
    )
    requests = []

    def transport(request):
        requests.append(request)
        if request.method == "POST":
            assert b"grant_type=refresh_token" in request.content
            return httpx.Response(200, json={"access_token": "new", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer new"
        if request.url.params.get("offset"):
            return httpx.Response(200, json={"items": [{"id": "second"}], "next": None})
        return httpx.Response(
            200,
            json={
                "items": [{"id": "first"}],
                "next": f"{API}/me/playlists?offset=1",
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        spotify = Spotify(config(spotify_token_key=key.decode()), db, client)
        assert [row["id"] for row in await spotify.playlists()] == ["first", "second"]
    assert len(requests) == 3
    stored = json.loads(Fernet(key).decrypt((await db.get("spotify_token")).encode()))
    assert stored["refresh_token"] == "refresh"


@pytest.mark.asyncio
async def test_pkce_exchange_and_legacy_playlist_endpoint(db):
    key = Fernet.generate_key().decode()
    requests = []

    def transport(request):
        requests.append(request)
        if request.method == "POST":
            assert b"grant_type=authorization_code" in request.content
            assert b"code_verifier=" in request.content
            assert b"client_secret" not in request.content
            return httpx.Response(
                200,
                json={
                    "access_token": "new",
                    "refresh_token": "refresh",
                    "expires_in": 3600,
                },
            )
        if request.url.path.endswith("/items"):
            return httpx.Response(404, json={"error": {"message": "Not found"}})
        return httpx.Response(200, json={"items": [item("a")], "next": None})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        spotify = Spotify(config(spotify_token_key=key, spotify_client_id="client"), db, client)
        url, state, verifier = spotify.authorization()
        assert f"state={state}" in url and "code_challenge_method=S256" in url
        assert verifier not in url
        await spotify.exchange("code", verifier)
        assert await spotify.items("p1") == [item("a")]
    assert len(requests) == 3


class FastArchive(TelegramArchive):
    async def call(self, operation, *, creates=False):
        self.next_call = 0
        return await super().call(operation, creates=creates)


@pytest.fixture
def bot():
    return SimpleNamespace(
        create_forum_topic=AsyncMock(return_value=SimpleNamespace(message_thread_id=40)),
        send_message=AsyncMock(side_effect=[SimpleNamespace(message_id=i) for i in range(100, 140)]),
        edit_message_text=AsyncMock(),
        edit_forum_topic=AsyncMock(),
        pin_chat_message=AsyncMock(),
    )


@pytest.mark.asyncio
async def test_incremental_sync_topic_mapping_and_removed_tracks(db, bot):
    spotify = SimpleNamespace(
        account_id=AsyncMock(return_value="owner"),
        playlists=AsyncMock(
            return_value=[
                {"id": "p1", "name": "اول", "snapshot_id": "v1", "owner": {"id": "owner"}},
                {"id": "p2", "name": "دوم", "snapshot_id": "v1", "owner": {"id": "owner"}},
            ]
        ),
        items=AsyncMock(side_effect=[[item("a"), item("a"), item("b")], [item("a")]]),
    )
    bot.create_forum_topic.side_effect = [
        SimpleNamespace(message_thread_id=40),
        SimpleNamespace(message_thread_id=41),
    ]
    sync = Synchronizer(db, FastArchive(bot, config(), db), spotify)
    await sync.run()
    assert bot.send_message.await_count == 5
    restarted = Database(str(db.engine.url))
    try:
        await Synchronizer(restarted, FastArchive(bot, config(), restarted), spotify).run()
    finally:
        await restarted.engine.dispose()
    assert bot.send_message.await_count == 5
    assert spotify.items.await_count == 2
    assert bot.create_forum_topic.await_count == 2
    spotify.playlists.return_value = [
        {"id": "p1", "name": "تغییر نام", "snapshot_id": "v2", "owner": {"id": "owner"}},
    ]
    spotify.items.side_effect = None
    spotify.items.return_value = [item("c"), item("a")]
    await sync.run()
    assert bot.send_message.await_count == 6
    assert bot.edit_forum_topic.await_count == 1
    async with db.sessions() as session:
        assert (await session.get(Topic, "spotify:p1")).thread == 40
        assert (await session.get(Topic, "spotify:p2")).thread == 41
        assert not (await session.get(Playlist, "spotify:p2")).active
        rows = list(await session.scalars(select(Membership).where(Membership.active.is_(True))))
        assert {(row.track.rsplit("/", 1)[-1], row.position) for row in rows} == {("a", 2), ("c", 1)}


@pytest.mark.asyncio
async def test_import_and_interrupted_delivery(db, bot, tmp_path):
    path = tmp_path / "Playlist1.json"
    cover = "https://example.test/cover.png"
    path.write_text(
        json.dumps(
            {
                "playlists": [
                    {
                        "name": "Archive",
                        "items": [item("a")],
                        "images": [{"url": cover}],
                    }
                ]
            }
        )
    )
    assert await import_export(db, path, "test") == 1
    async with db.sessions.begin() as session:
        session.add(Job(started="2026-01-01", status="running"))
    await db.recover()
    async with db.sessions() as session:
        assert (await session.get(Job, 1)).status == "interrupted"
        playlist = await session.scalar(select(Playlist))
        assert playlist.artwork_url == cover
    archive = FastArchive(bot, config(), db)
    topic = await archive.topic(playlist)
    await archive.summary(topic, playlist, 1, 0)
    assert cover in bot.send_message.await_args.args[1]
    operation = AsyncMock(
        side_effect=TelegramNetworkError(method=SendMessage(chat_id=-100111, text="track"), message="timeout")
    )
    with pytest.raises(UncertainDelivery):
        await archive.deliver(topic, "track:a", operation)
    with pytest.raises(UncertainDelivery):
        await archive.deliver(topic, "track:a", operation)
    assert operation.await_count == 1
    async with db.sessions() as session:
        row = await session.get(Delivery, (topic.playlist, 40, "track:a"))
        assert row.state == "pending"


@pytest.mark.asyncio
async def test_import_spotify_zip_reads_only_playlist_parts(db, tmp_path):
    path = tmp_path / "spotify.zip"
    with ZipFile(path, "w") as archive:
        for index in (1, 2):
            archive.writestr(
                f"Spotify Account Data/Playlist{index}.json",
                json.dumps({"playlists": [{"name": f"Archive {index}", "items": [item(str(index))]}]}),
            )
        archive.writestr("Spotify Account Data/Userdata.json", "ignored")
    assert await import_export(db, path, "personal") == 2
    assert await import_export(db, path, "personal") == 2
    async with db.sessions() as session:
        playlists = list(await session.scalars(select(Playlist)))
        assert len(playlists) == 2
        assert all(row.active for row in playlists)


@pytest.mark.asyncio
async def test_telegram_rate_limit_retry(db, bot, monkeypatch):
    monkeypatch.setattr("app.telegram.asyncio.sleep", AsyncMock())
    archive = FastArchive(bot, config(), db)
    operation = AsyncMock(
        side_effect=[
            TelegramRetryAfter(
                method=SendMessage(chat_id=-100111, text="track"), message="rate limit", retry_after=2
            ),
            42,
        ]
    )
    assert await archive.call(operation, creates=True) == 42
    assert operation.await_count == 2


def test_persian_audio_match_and_ambiguity():
    track = Track(title="آهنگ!", artist="علی‌ کریمی", duration_ms=180_000)
    first = AudioFile(title="آهنگ", artist="علي كريمي", duration_ms=180_000)
    second = AudioFile(title="آهنگ", artist="علی کریمی", duration_ms=180_100)
    assert normalize("علي‌ كريمي!") == "علی کریمی"
    assert match(track, [first], 90, 5) == (first, False)
    assert match(track, [first, second], 90, 5) == (None, True)


@pytest.mark.asyncio
async def test_unauthorized_controls_are_ignored():
    guard = AdminOnly({7})
    handler = AsyncMock()
    message = SimpleNamespace(from_user=SimpleNamespace(id=8), chat=SimpleNamespace(type="private"))
    await guard(handler, message, {})
    message.from_user.id = 7
    message.chat.type = "supergroup"
    await guard(handler, message, {})
    handler.assert_not_awaited()
    message.chat.type = "private"
    await guard(handler, message, {})
    handler.assert_awaited_once()
