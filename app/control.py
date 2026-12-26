import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable

from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import func, select

from app.audio import LocalAdapter, index_audio, normalize
from app.config import Settings
from app.database import AudioFile, Database, Failure, Job, Membership, Playlist, Track
from app.errors import ArchiveError
from app.sync import Synchronizer, safe_error

HELP = (
    "🎧 مدیریت بایگانی موسیقی\n"
    "/playlists — پلی‌لیست‌ها\n"
    "/sync — همگام‌سازی همه\n"
    "/sync_playlist — انتخاب پلی‌لیست برای همگام‌سازی\n"
    "/status — وضعیت و پیشرفت\n"
    "/retry — تلاش دوباره\n"
    "/search نام آهنگ — جست‌وجو\n"
    "/help — راهنما"
)
PAGE = 8
LOG = logging.getLogger(__name__)


class AdminOnly(BaseMiddleware):
    def __init__(self, admins: set[int]):
        self.admins = admins

    async def __call__(self, handler, event, data):
        user = event.from_user
        message = event.message if isinstance(event, CallbackQuery) else event
        if not user or user.id not in self.admins or not message or message.chat.type != "private":
            if isinstance(event, CallbackQuery):
                await event.answer("دسترسی مجاز نیست.", show_alert=True)
            return None
        return await handler(event, data)


def keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=value) for label, value in row] for row in rows
        ]
    )


HOME = [("خانه", "home")]
MENU = keyboard(
    [
        [("🎵 پلی‌لیست‌ها", "list:0"), ("🔄 همگام‌سازی", "sync")],
        [("📊 وضعیت سیستم", "status"), ("🔎 جست‌وجوی آهنگ", "search")],
        [("📁 فایل‌های صوتی", "audio"), ("⚙️ تنظیمات", "settings")],
        [("❌ خطاهای اخیر", "errors")],
    ]
)


def short_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:32]


class Control:
    def __init__(self, settings: Settings, db: Database, sync: Synchronizer):
        self.settings = settings
        self.db = db
        self.sync = sync
        self.tasks: set[asyncio.Task] = set()
        self.router = Router()
        guard = AdminOnly(settings.admins)
        self.router.message.outer_middleware(guard)
        self.router.callback_query.outer_middleware(guard)
        self.router.message.register(self.help, Command("start", "help"))
        self.router.message.register(self.playlists, Command("playlists", "sync_playlist"))
        self.router.message.register(self.start_sync, Command("sync", "retry"))
        self.router.message.register(self.status, Command("status"))
        self.router.message.register(self.search, Command("search"))
        self.router.callback_query.register(self.callback, F.data)

    async def help(self, message: Message) -> None:
        await message.answer(HELP, reply_markup=MENU)

    async def playlists(self, message: Message, page: int = 0) -> None:
        async with self.db.sessions() as session:
            query = select(Playlist).where(Playlist.active.is_(True)).order_by(Playlist.name, Playlist.key)
            rows = (await session.scalars(query.offset(page * PAGE).limit(PAGE + 1))).all()
        buttons = [
            [(f"{'✅' if row.enabled else '⏸'} {row.name[:45]}", f"playlist:{short_key(row.key)}")]
            for row in rows[:PAGE]
        ]
        navigation = []
        if page > 0:
            navigation.append(("قبلی", f"list:{page - 1}"))
        if len(rows) > PAGE:
            navigation.append(("بعدی", f"list:{page + 1}"))
        if navigation:
            buttons.append(navigation)
        await message.answer(
            "پلی‌لیست را انتخاب کنید." if rows else "پلی‌لیستی پیدا نشد.",
            reply_markup=keyboard([*buttons, HOME]),
        )

    async def status_text(self) -> str:
        async with self.db.sessions() as session:
            queries = [
                select(func.count()).select_from(Playlist).where(Playlist.active.is_(True)),
                select(func.count(func.distinct(Membership.track))).where(Membership.active.is_(True)),
                select(func.count()).select_from(Membership).where(Membership.active.is_(True)),
                select(func.count()).select_from(AudioFile),
                select(func.count()).select_from(Failure),
            ]
            counts = [await session.scalar(query) for query in queries]
            last = await session.scalar(select(Job).order_by(Job.id.desc()).limit(1))
            success = await session.scalar(
                select(Job.finished).where(Job.status == "success").order_by(Job.id.desc()).limit(1)
            )
        labels = ["پلی‌لیست‌ها", "آهنگ‌های یکتا", "جایگاه‌های فعال", "فایل‌های صوتی", "خطاهای ثبت‌شده"]
        lines = [f"{label}: {count}" for label, count in zip(labels, counts, strict=True)]
        lines.append(f"آخرین همگام‌سازی موفق: {success or 'ثبت نشده'}")
        if last:
            states = {
                "running": "در حال اجرا",
                "success": "موفق",
                "partial": "دارای خطا",
                "interrupted": "متوقف",
            }
            lines.append(f"آخرین اجرا: {states[last.status]}، پیشرفت {last.done} از {last.total}")
        return "\n".join(lines)

    async def status(self, message: Message) -> None:
        await message.answer(await self.status_text())

    async def search(self, message: Message, command: CommandObject) -> None:
        query = normalize((command.args or "")[:200])
        if not query:
            await message.answer("نام آهنگ را وارد کنید. نمونه: /search نام آهنگ")
            return
        async with self.db.sessions() as session:
            statement = select(Track).order_by(Track.title)
            tracks = await session.stream_scalars(statement)
            matches = []
            async for row in tracks:
                if query in normalize(f"{row.title} {row.artist}"):
                    matches.append(f"🎵 {row.title[:125]} — {row.artist[:100]}\n{row.url}")
                    if len(matches) == 10:
                        break
            await tracks.close()
        await message.answer("\n\n".join(matches) or "آهنگی پیدا نشد.")

    async def start_sync(self, message: Message, selected: str | None = None) -> None:
        if self.sync.lock.locked() or self.tasks:
            await message.answer("عملیات دیگری در حال اجراست.")
            return
        self.start(message, lambda: self.sync.run(selected))

    def start(self, message: Message, operation: Callable[[], Awaitable[str]]) -> None:
        async def run():
            try:
                result = await operation()
            except Exception as error:  # noqa: BLE001 - command task boundary
                result = safe_error(error)
            try:
                await message.answer(result)
            except TelegramAPIError:
                LOG.warning("management_result_delivery_failed")

        task = asyncio.create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def scan(self) -> str:
        if self.sync.lock.locked():
            raise ArchiveError("همگام‌سازی در حال اجراست.")
        async with self.sync.lock:
            count = await index_audio(self.db, LocalAdapter(self.settings.audio_library_path))
        return f"تعداد فایل‌های صوتی فهرست‌شده: {count}"

    async def errors(self, message: Message) -> None:
        async with self.db.sessions() as session:
            rows = (await session.scalars(select(Failure).order_by(Failure.updated.desc()).limit(5))).all()
        detail = "\n\n".join(f"{row.key}\n{row.detail[:500]}" for row in rows)
        await message.answer(
            detail or "خطایی ثبت نشده است.",
            reply_markup=keyboard([[("تلاش دوباره", "sync")], HOME]),
        )

    async def choose(self, message: Message, action: str, identifier: str) -> None:
        async with self.db.sessions() as session:
            rows = await session.scalars(select(Playlist).where(Playlist.active.is_(True)))
            row = next((item for item in rows if short_key(item.key) == identifier), None)
        if row is None:
            await message.answer("پلی‌لیست پیدا نشد.")
            return
        if action == "run":
            await self.start_sync(message, row.key)
        elif action == "toggle":
            if self.sync.lock.locked():
                await message.answer("همگام‌سازی در حال اجراست.")
                return
            async with self.sync.lock, self.db.sessions.begin() as session:
                current = await session.get(Playlist, row.key)
                current.enabled = not current.enabled
                enabled = current.enabled
            await message.answer("پلی‌لیست فعال شد." if enabled else "پلی‌لیست غیرفعال شد.")
        else:
            actions = [[("غیرفعال کردن" if row.enabled else "فعال کردن", f"toggle:{identifier}")]]
            if row.enabled:
                actions.append([("همگام‌سازی پلی‌لیست", f"run:{identifier}")])
            await message.answer(row.name[:250], reply_markup=keyboard([*actions, HOME]))

    async def callback(self, query: CallbackQuery) -> None:
        await query.answer()
        message = query.message
        if not isinstance(message, Message):
            return
        action, _, argument = query.data.partition(":")
        if action in {"playlist", "toggle", "run"}:
            await self.choose(message, action, argument)
        elif action == "home":
            await self.help(message)
        elif action == "list" and argument.isdecimal():
            await self.playlists(message, min(int(argument), 100_000))
        elif action == "sync":
            await self.start_sync(message)
        elif action == "status":
            await self.status(message)
        elif action == "search":
            await message.answer("نام آهنگ را وارد کنید. نمونه: /search نام آهنگ")
        elif action == "settings":
            await message.answer(
                f"زمان همگام‌سازی: {self.settings.sync_hour:02}:{self.settings.sync_minute:02}\n"
                f"منطقه زمانی: {self.settings.sync_timezone}\n"
                "برای تغییر برنامه زمانی، فایل تنظیمات را ویرایش و برنامه را دوباره راه‌اندازی کنید."
            )
        elif action == "audio":
            await message.answer(
                "فایل‌های مجاز را در پوشه صوتی قرار دهید.",
                reply_markup=keyboard(
                    [
                        [("اسکن فایل‌های صوتی", "scan")],
                        HOME,
                    ]
                ),
            )
        elif action == "scan":
            if self.sync.lock.locked() or self.tasks:
                await message.answer("عملیات دیگری در حال اجراست.")
            else:
                self.start(message, self.scan)
        elif action == "errors":
            await self.errors(message)
