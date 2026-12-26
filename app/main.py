import argparse
import asyncio
import contextlib
import json
import logging
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import BotCommand
from alembic import command
from alembic.config import Config
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from cryptography.fernet import Fernet
from filelock import FileLock, Timeout
from sqlalchemy import func, select

from app.audio import LocalAdapter, index_audio
from app.config import Settings
from app.control import Control
from app.database import Database, Delivery, Job, Membership, Playlist, Topic
from app.errors import ArchiveError
from app.library import import_export
from app.oauth import authorize
from app.spotify import Spotify
from app.sync import Synchronizer, safe_error
from app.telegram import TelegramArchive

LOG = logging.getLogger("archive")


class JsonLog(logging.Formatter):
    def format(self, record):
        return json.dumps(
            {
                "time": self.formatTime(record),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            },
            ensure_ascii=False,
        )


async def heartbeat(path: Path) -> None:
    while True:
        path.touch()
        await asyncio.sleep(10)


def create_bot(settings: Settings) -> Bot:
    settings.validate_bot()
    proxy = settings.telegram_proxy.get_secret_value() if settings.telegram_proxy else None
    session = AiohttpSession(proxy=proxy or None)
    return Bot(settings.telegram_bot_token.get_secret_value(), session=session)


async def serve(settings: Settings, db: Database, spotify: Spotify) -> None:
    await db.recover()
    async with create_bot(settings) as bot:
        telegram = TelegramArchive(bot, settings, db)
        await telegram.validate()
        target = f"{bot.id}:{settings.telegram_group_id}"
        previous = await db.get("telegram_target")
        if previous and previous != target:
            raise ArchiveError("این پایگاه داده به ربات یا گروه دیگری متصل است.")
        await db.put("telegram_target", target)
        sync = Synchronizer(db, telegram, spotify if settings.spotify_source else None)
        control = Control(settings, db, sync)
        dispatcher = Dispatcher()
        dispatcher.include_router(control.router)
        await bot.set_my_commands(
            [
                BotCommand(command=cmd, description=label)
                for cmd, label in [
                    ("help", "راهنما"),
                    ("playlists", "پلی‌لیست‌ها"),
                    ("sync", "همگام‌سازی همه"),
                    ("sync_playlist", "انتخاب پلی‌لیست"),
                    ("status", "وضعیت"),
                    ("retry", "تلاش دوباره"),
                    ("search", "جست‌وجو"),
                ]
            ]
        )
        await bot.delete_webhook(drop_pending_updates=False)
        scheduler = AsyncIOScheduler(timezone=ZoneInfo(settings.sync_timezone))

        async def scheduled() -> None:
            try:
                await sync.run()
            except ArchiveError:
                LOG.info("scheduled_sync_skipped_busy")
            except Exception:  # noqa: BLE001 - scheduler task boundary
                LOG.error("scheduled_sync_failed")

        scheduler.add_job(
            scheduled,
            "cron",
            hour=settings.sync_hour,
            minute=settings.sync_minute,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        scheduler.start()
        health = settings.state_path / "heartbeat"
        pulse = asyncio.create_task(heartbeat(health))
        try:
            await dispatcher.start_polling(
                bot,
                close_bot_session=False,
                allowed_updates=dispatcher.resolve_used_update_types(),
                handle_as_tasks=False,
            )
        finally:
            scheduler.shutdown(wait=False)
            for task in control.tasks.copy():
                task.cancel()
            await asyncio.gather(*control.tasks, return_exceptions=True)
            async with sync.lock:
                pass
            pulse.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pulse
            health.unlink(missing_ok=True)


async def recover_cli(db: Database, args) -> None:
    if args.action == "pending":
        async with db.sessions() as session:
            topics = await session.scalars(select(Topic).where(Topic.state == "pending"))
            for row in topics:
                print("topic", row.playlist, row.name)
            messages = await session.scalars(select(Delivery).where(Delivery.state == "pending"))
            for row in messages:
                print("message", row.playlist, row.thread, row.item)
        return
    async with db.sessions.begin() as session:
        if args.action in {"resolve-topic", "bind-topic"}:
            row = await session.get(Topic, args.playlist)
            if args.action == "resolve-topic" and (row is None or row.state != "pending"):
                raise ArchiveError("ساخت موضوع نامشخصی برای این پلی‌لیست ثبت نشده است.")
            if args.action == "bind-topic":
                if args.thread <= 1 or row is not None or not await session.get(Playlist, args.playlist):
                    raise ArchiveError("اتصال موضوع به پلی‌لیست امکان‌پذیر نیست.")
                row = Topic(playlist=args.playlist, name="", state="new")
                session.add(row)
            if args.thread == 1 or args.thread < 0:
                raise ArchiveError("شناسه موضوع باید بزرگ‌تر از ۱ باشد.")
            if args.thread and await session.scalar(select(Topic).where(Topic.thread == args.thread)):
                raise ArchiveError("این موضوع به پلی‌لیست دیگری متصل است.")
            row.thread = args.thread or None
            row.state = "ready" if args.thread else "new"
        else:
            row = await session.get(Delivery, (args.playlist, args.thread, args.item))
            if row is None or row.state != "pending" or args.message < 0:
                raise ArchiveError("ارسال نامشخصی با این مشخصات پیدا نشد.")
            if args.message:
                row.message = args.message
                row.state = "sent"
            else:
                await session.delete(row)


async def dispatch(settings: Settings, args) -> None:
    db = Database(settings.database_url)
    try:
        async with httpx.AsyncClient(timeout=25, follow_redirects=False) as client:
            spotify = Spotify(settings, db, client)
            if args.action == "check-telegram":
                async with create_bot(settings) as bot:
                    await TelegramArchive(bot, settings, db).validate()
                print("Telegram bot, private forum, and topic permissions verified.")
            elif args.action == "auth":
                await authorize(spotify, args.bind)
                print("Spotify authorization saved.")
            elif args.action == "import":
                total = await import_export(db, Path(args.path), args.namespace)
                print(f"Imported {total} playlists.")
            elif args.action == "scan-audio":
                count = await index_audio(db, LocalAdapter(settings.audio_library_path))
                print(f"Indexed {count} audio files.")
            elif args.action == "serve":
                await serve(settings, db, spotify)
            else:
                await recover_cli(db, args)
    finally:
        await db.engine.dispose()


async def audit(settings: Settings) -> None:
    db = Database(settings.database_url)
    try:
        async with db.sessions() as session:
            filters = {
                "playlists": (Playlist, Playlist.active.is_(True)),
                "track_positions": (Membership, Membership.active.is_(True)),
                "topics": (Topic, Topic.state == "ready"),
                "archive_messages": (Delivery, Delivery.state == "sent"),
                "pending_messages": (Delivery, Delivery.state == "pending"),
                "pending_topics": (Topic, Topic.state == "pending"),
            }
            report = {
                name: await session.scalar(select(func.count()).select_from(model).where(condition))
                for name, (model, condition) in filters.items()
            }
            report["unique_tracks"] = await session.scalar(
                select(func.count(func.distinct(Membership.track))).where(Membership.active.is_(True))
            )
            latest = await session.scalar(select(Job).order_by(Job.id.desc()).limit(1))
            if latest:
                report["latest_job"] = {
                    "id": latest.id,
                    "status": latest.status,
                    "playlists_checked": latest.done,
                    "finished": latest.finished,
                }
            print(json.dumps(report, indent=2))
    finally:
        await db.engine.dispose()


def arguments():
    parser = argparse.ArgumentParser(description="Spotify Telegram Archive")
    sub = parser.add_subparsers(dest="action", required=True)
    for name in ("serve", "key", "scan-audio", "pending", "health", "migrate", "check-telegram", "audit"):
        sub.add_parser(name)
    auth = sub.add_parser("auth")
    auth.add_argument("--bind", default="127.0.0.1", choices=["127.0.0.1", "0.0.0.0"])
    ingest = sub.add_parser("import")
    ingest.add_argument("path")
    ingest.add_argument("--namespace", default="personal")
    for action in ("resolve-topic", "bind-topic", "resolve-message"):
        resolve = sub.add_parser(action)
        resolve.add_argument("playlist")
        resolve.add_argument("thread", type=int)
        if action == "resolve-message":
            resolve.add_argument("item")
            resolve.add_argument("message", type=int)
    return parser.parse_args()


def main() -> None:
    args = arguments()
    if args.action == "key":
        print(Fernet.generate_key().decode())
        return
    try:
        settings = Settings()
        if args.action == "health":
            path = settings.state_path / "heartbeat"
            if not path.exists() or time.time() - path.stat().st_mtime > 45:
                raise SystemExit(1)
            return
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLog())
        logging.basicConfig(level=settings.log_level.upper(), handlers=[handler])
        # HTTP client request logs can include sensitive URL components.
        for logger in ("httpx", "httpcore", "aiogram"):
            logging.getLogger(logger).disabled = True
        if args.action == "audit":
            asyncio.run(audit(settings))
            return
        settings.state_path.mkdir(parents=True, exist_ok=True)
        with FileLock(settings.state_path / "archive.lock", timeout=0):
            if args.action == "serve":
                (settings.state_path / "heartbeat").unlink(missing_ok=True)
            command.upgrade(Config("alembic.ini"), "head")
            if args.action != "migrate":
                asyncio.run(dispatch(settings, args))
    except Timeout:
        raise SystemExit("Another archive process is running. Stop it before running this command.") from None
    except KeyboardInterrupt:
        pass
    except Exception as error:  # noqa: BLE001 - CLI boundary, keep secrets out of tracebacks
        LOG.error("%s", safe_error(error))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
