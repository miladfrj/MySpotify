import asyncio
import html
import time
from collections.abc import Awaitable, Callable
from typing import TypeVar

from aiogram import Bot
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import FSInputFile
from sqlalchemy import select

from app.audio import file_digest
from app.config import Settings
from app.database import AudioFile, Database, Delivery, Playlist, Topic, Track
from app.errors import ArchiveError, UncertainDelivery

T = TypeVar("T")
THREAD_ERRORS = ("message thread not found", "topic_deleted", "topic not found", "topic_id_invalid")


def duration_text(milliseconds: int) -> str:
    if milliseconds <= 0:
        return "نامشخص"
    seconds = milliseconds // 1000
    return f"{seconds // 60:02}:{seconds % 60:02}"


def track_text(track: Track, position: int, copies: int) -> str:
    lines = [
        f"🎵 آهنگ: {track.title[:250]}",
        f"🎤 خواننده: {track.artist[:180] or 'نامشخص'}",
        f"💿 آلبوم: {track.album[:150] or 'نامشخص'}",
        f"⏱ مدت: {duration_text(track.duration_ms)}",
        f"🔢 جایگاه هنگام انتشار: {position}",
    ]
    if copies > 1:
        lines.append(f"تعداد تکرار هنگام انتشار: {copies}")
    if not track.available:
        lines.append("⚠️ این آهنگ در اسپاتیفای در دسترس نیست.")
    if track.url:
        lines.append(f"🔗 اسپاتیفای: {track.url}")
    return "\n".join(lines)


class MissingTopic(ArchiveError):
    pass


class TelegramArchive:
    def __init__(self, bot: Bot, settings: Settings, db: Database):
        self.bot = bot
        self.settings = settings
        self.db = db
        self.group = settings.telegram_group_id
        self.next_call = 0.0

    async def call(self, operation: Callable[[], Awaitable[T]], *, creates: bool = False) -> T:
        for attempt in range(5):
            await asyncio.sleep(max(0, self.next_call - time.monotonic()))
            self.next_call = time.monotonic() + 3.1
            try:
                return await operation()
            except TelegramRetryAfter as error:
                if attempt == 4 or error.retry_after > 300:
                    raise ArchiveError("تلگرام درخواست‌ها را محدود کرده است. بعداً دوباره تلاش کنید.") from None
                await asyncio.sleep(error.retry_after)
            except TelegramBadRequest as error:
                description = error.message.casefold()
                if any(marker in description for marker in THREAD_ERRORS):
                    raise MissingTopic("موضوع تلگرام پیدا نشد.") from None
                if "message is not modified" in description or "topic_not_modified" in description:
                    return None
                raise
            except TelegramForbiddenError:
                raise ArchiveError("ربات اجازه انجام عملیات در گروه را ندارد.") from None
            except (TelegramNetworkError, TelegramServerError):
                if creates:
                    raise UncertainDelivery(
                        "نتیجه ارسال تلگرام مشخص نیست. سابقه ارسال را بررسی کنید."
                    ) from None
                if attempt == 4:
                    raise ArchiveError("ارتباط با تلگرام برقرار نشد.") from None
                await asyncio.sleep(2**attempt)
        raise AssertionError("unreachable")

    async def validate(self) -> None:
        chat = await self.bot.get_chat(self.group)
        if chat.type != "supergroup" or not chat.is_forum or getattr(chat, "username", None):
            raise ArchiveError("گروه مقصد باید ابرگروه خصوصی با موضوع‌های فعال باشد.")
        me = await self.bot.get_me()
        member = await self.bot.get_chat_member(self.group, me.id)
        if member.status != "administrator" or not getattr(member, "can_manage_topics", False):
            raise ArchiveError("ربات باید مدیر گروه با مجوز مدیریت موضوع‌ها باشد.")

    async def topic(self, playlist: Playlist) -> Topic:
        name = f"🎧 {playlist.name.strip()}"[:128]
        async with self.db.sessions.begin() as session:
            topic = await session.get(Topic, playlist.key)
            if topic is None:
                topic = Topic(playlist=playlist.key, state="new", name=name)
                session.add(topic)
            if topic.state == "pending":
                raise UncertainDelivery(
                    "ساخت موضوع نامشخص است. شناسه موضوع را با فرمان resolve-topic ثبت کنید."
                )
            create = topic.state == "new"
            if create:
                topic.state = "pending"
        if create:
            try:
                remote = await self.call(lambda: self.bot.create_forum_topic(self.group, name), creates=True)
            except UncertainDelivery:
                raise
            except (TelegramBadRequest, ArchiveError):
                topic.state = "new"
                async with self.db.sessions.begin() as session:
                    await session.merge(topic)
                raise
            topic.thread = remote.message_thread_id
            topic.state = "ready"
            topic.name = name
        elif topic.name != name:
            await self.call(lambda: self.bot.edit_forum_topic(self.group, topic.thread, name=name))
            topic.name = name
        async with self.db.sessions.begin() as session:
            await session.merge(topic)
        return topic

    async def deliver(
        self,
        topic: Topic,
        item: str,
        operation: Callable[[], Awaitable],
        audio: AudioFile | None = None,
        track_key: str | None = None,
    ) -> int:
        key = (topic.playlist, topic.thread, item)
        async with self.db.sessions.begin() as session:
            previous = await session.get(Delivery, key)
            if previous:
                if previous.state == "sent":
                    return previous.message
                raise UncertainDelivery("ارسال قبلی نامشخص است. از فرمان resolve-message استفاده کنید.")
            session.add(
                Delivery(
                    playlist=topic.playlist,
                    thread=topic.thread,
                    item=item,
                    state="pending",
                    track_key=track_key,
                )
            )
        try:
            sent = await self.call(operation, creates=True)
        except UncertainDelivery:
            raise
        except (ArchiveError, TelegramBadRequest):
            async with self.db.sessions.begin() as session:
                await session.delete(await session.get(Delivery, key))
            raise
        async with self.db.sessions.begin() as session:
            delivery = await session.get(Delivery, key)
            delivery.state = "sent"
            delivery.message = sent.message_id
            if audio and sent.audio:
                cached = await session.get(AudioFile, audio.digest)
                if cached:
                    cached.file_id = sent.audio.file_id
                    audio.file_id = sent.audio.file_id
            elif audio and sent.document:
                cached = await session.get(AudioFile, audio.digest)
                if cached:
                    cached.file_id = sent.document.file_id
                    audio.file_id = sent.document.file_id
        return sent.message_id

    async def post_track(self, topic: Topic, track: Track, position: int, copies: int) -> None:
        await self.deliver(
            topic,
            f"track:{track.key}",
            lambda: self.bot.send_message(
                self.group,
                track_text(track, position, copies),
                message_thread_id=topic.thread,
                link_preview_options={"is_disabled": True},
            ),
        )

    async def post_audio(self, topic: Topic, track: Track, audio: AudioFile) -> None:
        key = (topic.playlist, topic.thread, f"audio:{audio.digest}")
        async with self.db.sessions() as session:
            prior = await session.get(Delivery, key)
            if prior is None:
                prior = await session.scalar(
                    select(Delivery).where(
                        Delivery.playlist == topic.playlist,
                        Delivery.thread == topic.thread,
                        Delivery.track_key == track.key,
                    )
                )
            if prior and prior.state == "sent":
                return
            if prior:
                raise UncertainDelivery("ارسال قبلی فایل صوتی نامشخص است.")
        path = (self.settings.audio_library_path / audio.path).resolve()
        if not path.is_relative_to(self.settings.audio_library_path.resolve()) or not path.is_file():
            raise ArchiveError("فایل صوتی پیدا نشد. پوشه صوتی را دوباره اسکن کنید.")
        if path.stat().st_size > 50_000_000:
            raise ArchiveError("حجم فایل صوتی از سقف ارسال تلگرام بیشتر است.")
        if not audio.file_id and await asyncio.to_thread(file_digest, path) != audio.digest:
            raise ArchiveError("فایل صوتی تغییر کرده است. پوشه صوتی را دوباره اسکن کنید.")
        kwargs = {"chat_id": self.group, "message_thread_id": topic.thread}
        caption = f"🎵 {track.title[:180]}\n🎤 {track.artist[:180]}"
        if path.suffix.lower() in {".mp3", ".m4a"}:

            def send(payload):
                return self.bot.send_audio(
                    **kwargs,
                    audio=payload,
                    caption=caption,
                    title=track.title[:64],
                    performer=track.artist[:64],
                    duration=round(audio.duration_ms / 1000),
                )
        else:

            def send(payload):
                return self.bot.send_document(**kwargs, document=payload, caption=caption)

        try:
            await self.deliver(
                topic,
                key[2],
                lambda: send(audio.file_id or FSInputFile(path)),
                audio,
                track.key,
            )
        except TelegramBadRequest as error:
            if not audio.file_id or "file identifier" not in error.message.casefold():
                raise
            if await asyncio.to_thread(file_digest, path) != audio.digest:
                raise ArchiveError("فایل صوتی تغییر کرده است.") from None
            await self.deliver(topic, key[2], lambda: send(FSInputFile(path)), audio, track.key)

    async def summary(self, topic: Topic, playlist: Playlist, count: int, removed: int) -> None:
        body = (
            f"📋 {html.escape(playlist.name[:250])}\n"
            f"تعداد جایگاه‌های فعلی: {count}\nجایگاه‌های بایگانی‌شده: {removed}\n"
            f"آخرین همگام‌سازی: {html.escape(playlist.updated)}\n"
            f"{html.escape(playlist.url)}"
        )
        if playlist.artwork_url:
            cover = html.escape(playlist.artwork_url, quote=True)
            body += f'\n🖼 <a href="{cover}">تصویر پلی‌لیست</a>'
        if topic.summary:
            try:
                await self.call(
                    lambda: self.bot.edit_message_text(
                        text=body,
                        chat_id=self.group,
                        message_id=topic.summary,
                        parse_mode="HTML",
                        link_preview_options={"is_disabled": True},
                    )
                )
            except TelegramBadRequest as error:
                if "message to edit not found" not in error.message.casefold():
                    raise
                await self.call(
                    lambda: self.bot.edit_forum_topic(
                        self.group,
                        topic.thread,
                        name=topic.name,
                    )
                )
                async with self.db.sessions.begin() as session:
                    old = await session.get(Delivery, (topic.playlist, topic.thread, "summary"))
                    if old:
                        await session.delete(old)
                    topic.summary = None
                    topic.pinned = False
                    await session.merge(topic)
        if topic.summary is None:
            topic.summary = await self.deliver(
                topic,
                "summary",
                lambda: self.bot.send_message(
                    self.group,
                    body,
                    message_thread_id=topic.thread,
                    parse_mode="HTML",
                    link_preview_options={"is_disabled": True},
                ),
            )
            async with self.db.sessions.begin() as session:
                await session.merge(topic)
        if not topic.pinned:
            try:
                await self.call(
                    lambda: self.bot.pin_chat_message(self.group, topic.summary, disable_notification=True)
                )
            except (TelegramBadRequest, ArchiveError):
                return
            topic.pinned = True
            async with self.db.sessions.begin() as session:
                await session.merge(topic)

    async def reset_topic(self, key: str) -> None:
        async with self.db.sessions.begin() as session:
            topic = await session.get(Topic, key)
            if topic:
                topic.state = "new"
                topic.thread = None
                topic.summary = None
                topic.pinned = False
