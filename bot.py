"""Telegram music search and recognition bot. Python 3.11+."""

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
import time
from collections import OrderedDict
from html import escape
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from aiogram import Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramUnauthorizedError,
)
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    FSInputFile,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedAudio,
    InputMediaAudio,
    InputTextMessageContent,
    Message,
)

import admin
from core import (
    MAX_INPUT,
    MAX_PAGES,
    PAGE_SIZE,
    WELCOME,
    UserError,
    audio_keyboard,
    keyboard,
    media_url,
    normalize,
    recognition_keyboard,
)
from services import (
    PROVIDER_ERRORS,
    download,
    download_video,
    fetch_lyrics,
    recognize,
    search,
    ytdlp,
)
from store import Store
from telegram_client import create_bot

dp = Router()
db = None
username = ""
sessions = OrderedDict()
active = set()
running = {}
REQUEST_ERRORS = (*PROVIDER_ERRORS, TelegramAPIError, sqlite3.Error)
MAX_PENDING = 6
workers = asyncio.Semaphore(3)
_audio_locks = WeakValueDictionary()


def audio_lock(video_id):
    # A lock survives only while an upload or a waiter holds a reference.
    return _audio_locks.setdefault(video_id, asyncio.Lock())


SESSION_TTL = 3600
log = logging.getLogger("music_bot")


def load_env():
    path = Path(__file__).with_name(".env")
    if path.exists():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip() and not line.lstrip().startswith("#"):
                name, sep, value = line.partition("=")
                if sep:
                    os.environ.setdefault(name.strip(), value.strip().strip("\"'"))


def remember(query, tracks, owner, chat):
    key = secrets.token_hex(6)
    sessions[key] = {
        "query": query,
        "tracks": tracks,
        "owner": owner,
        "created": time.monotonic(),
        "chat": chat,
        "visible": min(PAGE_SIZE, len(tracks)),
    }
    prune_sessions()
    return key


async def send_audio(message, track):
    async with audio_lock(track["id"]):
        return await deliver_audio(message, track)


async def deliver_audio(message, track):
    video_id = track["id"]
    record = db.media("audio:" + video_id)
    caption = f'<a href="https://t.me/{username}?start=music_yt_{video_id}">@{username}</a> | <a href="https://song.link/y/{video_id}">info</a>'
    kwargs = {
        "title": track["title"][:128],
        "performer": track.get("artist", "")[:128] or None,
        "caption": caption,
        "parse_mode": "HTML",
        "reply_markup": audio_keyboard(video_id),
    }
    if record:
        try:
            return await message.answer_audio(record["file_id"], **kwargs)
        except TelegramBadRequest as error:
            # Retry only invalid cached files, never ambiguous delivery failures.
            if not any(
                marker in error.message.lower()
                for marker in (
                    "wrong file identifier",
                    "file reference expired",
                    "file_reference_expired",
                    "wrong remote file identifier",
                )
            ):
                raise
            db.forget("audio:" + video_id)
    with tempfile.TemporaryDirectory(prefix="music-bot-") as directory:
        path = await download(f"https://www.youtube.com/watch?v={video_id}", directory)
        sent = await message.answer_audio(FSInputFile(path), **kwargs)
        db.save_media("audio:" + video_id, {**track, "file_id": sent.audio.file_id})
        return sent


async def send_video(message, url):
    key = secrets.token_hex(12)
    with tempfile.TemporaryDirectory(prefix="music-bot-") as directory:
        path = await download_video(url, directory)
        caption = f'<a href="{escape(url, quote=True)}">\u200b\u200b</a><a href="https://t.me/{username}?start=video_id_{key}">🎧 Shazam</a> | <a href="{escape(url, quote=True)}">source</a>'
        sent = await message.answer_video(
            FSInputFile(path),
            caption=caption,
            parse_mode="HTML",
            supports_streaming=True,
            reply_markup={
                "inline_keyboard": [
                    [{"text": "🎵 Распознать музыку 🎵", "callback_data": f"recognize:{key}:0"}],
                    [{"text": "🔍", "switch_inline_query_current_chat": ""}],
                ]
            },
        )
        db.save_media("video:" + key, {"url": url, "file_id": sent.video.file_id})
        if "tiktok.com" in (urlsplit(url).hostname or ""):
            try:
                track = await recognize(str(path), directory)
                if track:
                    await recognized(sent, track, message.from_user.id, key)
            except REQUEST_ERRORS as error:
                log.warning("Automatic recognition failed: %s", type(error).__name__)


async def recognized(message, track, owner, key=None):
    title, artist = (
        str(track.get("title") or "Без названия")[:200],
        str(track.get("subtitle") or "")[:200],
    )
    edit_video = bool(key and message.video)
    key = key or secrets.token_hex(12)
    db.save_media("match:" + key, {"title": title, "artist": artist})
    caption = f"<code>{escape(title)} — {escape(artist)}</code>\n\n@{username}"
    if edit_video:
        video = db.media("video:" + key) or {}
        if video.get("url"):
            url = escape(video["url"], quote=True)
            caption = f'<code>{escape(title)} — {escape(artist)}</code>\n<a href="https://t.me/{username}?start=video_id_{key}">🎧 Shazam</a> | <a href="{url}">source</a>'
        await message.edit_caption(
            caption=caption,
            parse_mode="HTML",
            reply_markup=recognition_keyboard(key, title, artist),
        )
    else:
        await message.answer(
            caption, parse_mode="HTML", reply_markup=recognition_keyboard(key, title, artist)
        )
    try:
        results = await search(f"{title} {artist}", PAGE_SIZE)
        if results:
            await send_audio(message, results[0])
            return
    except REQUEST_ERRORS as error:
        log.warning("Matched audio unavailable: %s", type(error).__name__)
    await message.answer("Трек распознан, но аудио недоступно. Попробуй ссылки выше.")


def prune_sessions():
    now = time.monotonic()
    for key in tuple(sessions):
        if now - sessions[key]["created"] <= SESSION_TTL:
            break
        sessions.pop(key)
    while len(sessions) > 500:
        sessions.popitem(last=False)


async def show_results(message, query, owner):
    tracks = await search(query, PAGE_SIZE + 1)
    if not tracks:
        await message.answer("Ничего не нашлось 😔 Попробуй другое название или отправь музыку.")
        return
    key = remember(query, tracks, owner, message.chat.id)
    await message.answer(
        "🔍",
        reply_parameters={"message_id": message.message_id},
        reply_markup=keyboard(key, tracks, 0, len(tracks) > PAGE_SIZE),
    )


@dp.message(Command("start"))
async def start(message: Message):
    payload = (message.text or message.caption or "").partition(" ")[2].strip()
    if payload.startswith("music_yt_") and re.fullmatch(r"[A-Za-z0-9_-]{11}", payload[9:]):
        video_id = payload[9:]

        async def operation():
            track = db.media("audio:" + video_id) or db.media("track:" + video_id)
            if not track:
                raw = await ytdlp(
                    "--skip-download",
                    "--dump-single-json",
                    "--",
                    f"https://www.youtube.com/watch?v={video_id}",
                )
                matches = normalize([json.loads(raw)])
                if not matches:
                    raise UserError("Трек недоступен. Попробуй новый поиск.")
                track = matches[0]
            await send_audio(message, track)

        await execute(message, message.from_user.id, operation)
        return
    if re.fullmatch(r"lyrics_[A-Za-z0-9_-]{11}", payload):
        track = db.media("audio:" + payload[7:])
        if track:
            await execute(message, message.from_user.id, lambda: send_lyrics(message, track))
        else:
            await message.answer("Трек не найден. Попробуй новый поиск.")
        return
    if payload.startswith("video_id_"):
        video = db.media("video:" + payload[9:])
        if video:
            await message.answer_video(
                video["file_id"],
                reply_markup={
                    "inline_keyboard": [
                        [
                            {
                                "text": "🎵 Распознать музыку 🎵",
                                "callback_data": f"recognize:{payload[9:]}:0",
                            }
                        ]
                    ]
                },
            )
            return

    await message.answer(db.get("welcome", WELCOME))
    if admin.allowed(message):
        await message.answer("/admin — доступные команды администратора")


@dp.message(Command("help"))
async def help_message(message: Message):
    await message.answer(
        "Напиши название песни или имя исполнителя. Выбери трек из списка.\n"
        "Для распознавания пришли запись до 20 МБ. Музыка должна звучать в первые 12 секунд.\n"
        "/cancel — остановить запрос\n/privacy — обработка данных\n/id — узнать свой ID"
    )


@dp.message(Command("privacy"))
async def privacy(message: Message):
    await message.answer(
        "Текст поиска передаётся YouTube. Из аудио и видео создаётся 12-секундный "
        "фрагмент для распознавания через ShazamIO. Временные файлы удаляются после "
        "обработки. Запросы и найденные треки хранятся в памяти до часа. "
        "Ссылки обрабатываются через yt-dlp на соответствующем сайте. "
        "Название и исполнитель передаются LRCLIB для поиска текста. "
        "ID чатов и пользователей, реферальные переходы, ссылки на видео, названия, исполнители и ID медиа сохраняются в базе бота. Выбранные инлайн-треки могут попасть в служебный чат."
    )


async def execute(message, owner, operation):
    if owner in active:
        await message.answer("⏳ Уже обрабатываю твой запрос. Для отмены отправь /cancel.")
        return
    if len(active) >= MAX_PENDING:
        await message.answer("Сейчас много запросов. Попробуй чуть позже.")
        return
    active.add(owner)
    running[owner] = asyncio.current_task()
    status = None
    try:
        status = await message.answer("🔎 Ищу музыку…")
        async with workers:
            await operation()
    except UserError as error:
        await message.answer(str(error))
    except TimeoutError:
        await message.answer("Сервис долго не отвечает. Попробуй ещё раз позже.")
    except REQUEST_ERRORS as error:
        log.warning("Request failed: %s", type(error).__name__)
        await message.answer(
            "Не удалось обработать запрос 😔 Попробуй ещё раз или отправь другой фрагмент."
        )
    finally:
        active.discard(owner)
        running.pop(owner, None)
        if status:
            try:
                await status.delete()
            except TelegramAPIError as error:
                log.debug("Cannot delete status: %s", type(error).__name__)


@dp.message(F.text)
async def text(message: Message):
    query = message.text.strip()
    if query == "🔍":
        await message.answer("Отправь название, слова песни или фрагмент музыки 🎶")
        return
    if not 1 <= len(query) <= 300:
        await message.answer("Отправь запрос длиной до 300 символов.")
        return

    async def operation():
        if query.lower().startswith(("http://", "https://")):
            url = media_url(query)
            await send_video(message, url)
        else:
            await show_results(message, query, message.from_user.id)

    await execute(message, message.from_user.id, operation)


@dp.message(F.voice | F.audio | F.video | F.video_note | F.document)
async def media(message: Message):
    attachment = (
        message.voice or message.audio or message.video or message.video_note or message.document
    )
    if message.document and not (message.document.mime_type or "").startswith(("audio/", "video/")):
        await message.answer("Отправь аудио или видео, пожалуйста.")
        return
    if attachment.file_size and attachment.file_size > MAX_INPUT:
        await message.answer("Файл слишком большой. Пришли фрагмент до 20 МБ.")
        return

    async def operation():
        remote = await message.bot.get_file(attachment.file_id)
        if remote.file_size and remote.file_size > MAX_INPUT:
            raise UserError("Пришли фрагмент до 20 МБ.")
        with tempfile.TemporaryDirectory(prefix="music-bot-") as directory:
            source = Path(directory) / "input"
            await message.bot.download_file(remote.file_path, destination=source, timeout=60)
            if source.stat().st_size > MAX_INPUT:
                raise UserError("Пришли фрагмент до 20 МБ.")
            track = await recognize(str(source), directory)
            if not track:
                await message.answer("Не узнал музыку 😔 Пришли фрагмент, где её слышно чётче.")
                return
            await recognized(message, track, message.from_user.id)

    await execute(message, message.from_user.id, operation)


async def send_lyrics(message, record):
    lyrics = await fetch_lyrics(record)
    heading = f"<code>{escape(record['title'])} — {escape(record.get('artist', ''))}</code>\n\n"
    body = lyrics or "Для этого трека лирика недоступна."
    for offset in range(0, len(body), 3000):
        await message.answer(
            heading + escape(body[offset : offset + 3000]) + f"\n\n@{username}", parse_mode="HTML"
        )


@dp.callback_query()
async def callback(call: CallbackQuery):
    prune_sessions()
    special = re.fullmatch(r"(lyrics|recognize|wrong):([A-Za-z0-9_-]{11,24}):0", call.data or "")
    if special and isinstance(call.message, Message):
        action, key = special.groups()
        record = db.media(
            ("audio:" if action == "lyrics" else "video:" if action == "recognize" else "match:")
            + key
        )
        if not record:
            await call.answer("Данные не найдены. Отправь запрос заново.", show_alert=True)
            return
        await call.answer()

        async def operation():
            if action == "lyrics":
                await send_lyrics(call.message, record)
                await call.message.edit_reply_markup(reply_markup=audio_keyboard(key, lyrics=False))
            elif action == "recognize":
                with tempfile.TemporaryDirectory(prefix="music-bot-") as directory:
                    source = await download(record["url"], directory)
                    track = await recognize(str(source), directory)
                    if track:
                        await recognized(call.message, track, call.from_user.id, key)
                    else:
                        await call.message.answer("Не узнал музыку 😔 Пришли другой фрагмент.")
            else:
                query = f"{record['title']} {record['artist']}"
                tracks = await search(query, PAGE_SIZE + 1)
                if not tracks:
                    await call.message.answer(
                        "Других вариантов не нашлось. Попробуй другой фрагмент."
                    )
                    return
                session_key = remember(query, tracks, call.from_user.id, call.message.chat.id)
                await call.message.edit_reply_markup(
                    reply_markup=recognition_keyboard(
                        key, record["title"], record["artist"], wrong=False
                    )
                )
                await call.message.answer(
                    "Вот всё, что мы нашли",
                    reply_markup=keyboard(session_key, tracks, 0, len(tracks) > PAGE_SIZE),
                )

        await execute(call.message, call.from_user.id, operation)
        return
    try:
        action, key, number = (call.data or "").split(":")
        index = int(number)
        session = sessions[key]
        if (
            action not in {"play", "more"}
            or index < 0
            or not isinstance(call.message, Message)
            or session["owner"] != call.from_user.id
            or session["chat"] != call.message.chat.id
        ):
            raise ValueError()
        if action == "play" and index >= session["visible"]:
            raise ValueError()
        if action == "more" and not (
            1 <= index < MAX_PAGES
            and index * PAGE_SIZE == session["visible"]
            and len(session["tracks"]) > session["visible"]
        ):
            raise ValueError()
    except (ValueError, KeyError, TypeError):
        await call.answer(
            "Поиск устарел или принадлежит другому пользователю. Отправь запрос заново.",
            show_alert=True,
        )
        return
    await call.answer()

    async def operation():
        if action == "more":
            if session["visible"] != index * PAGE_SIZE:
                return
            start = index * PAGE_SIZE
            end = start + PAGE_SIZE
            found = await search(session["query"], end + 1)
            # Keep indices stable for buttons in earlier messages, even if rankings change.
            tracks = session["tracks"].copy()
            seen = {item["id"] for item in tracks}
            tracks.extend(item for item in found if item["id"] not in seen)
            await call.message.answer(
                "🔍", reply_markup=keyboard(key, tracks, index, len(tracks) > end)
            )
            session.update(tracks=tracks, visible=min(end, len(tracks)))
        else:
            track = session["tracks"][index]
            await send_audio(call.message, track)

    await execute(call.message, call.from_user.id, operation)


@dp.inline_query()
async def inline(query: InlineQuery):
    if not db.get("inline", True) or not 1 <= len(query.query.strip()) <= 300:
        await query.answer([], cache_time=1, is_personal=True)
        return
    if query.from_user.id in active or len(active) >= MAX_PENDING:
        await query.answer([], cache_time=1, is_personal=True)
        return
    active.add(query.from_user.id)
    try:
        page = int(query.offset or 0)
        if not 0 <= page < MAX_PAGES:
            raise ValueError()
        start = page * PAGE_SIZE
        end = start + PAGE_SIZE
        async with asyncio.timeout(8):
            async with workers:
                tracks = await search(query.query.strip(), end + 1)
        page_tracks = tracks[start:end]
        db.save_many(("track:" + item["id"], item) for item in page_tracks)
        results = []
        for track in page_tracks:
            video_id = track["id"]
            cached = db.media("audio:" + video_id)
            if cached:
                results.append(
                    InlineQueryResultCachedAudio(
                        id=video_id,
                        audio_file_id=cached["file_id"],
                        reply_markup=audio_keyboard(video_id, inline_bot=username),
                    )
                )
            else:
                link = f"https://t.me/{username}?start=music_yt_{video_id}"
                results.append(
                    InlineQueryResultArticle(
                        id=video_id,
                        title=track["title"],
                        description=track.get("artist", ""),
                        input_message_content=InputTextMessageContent(
                            message_text=f"🎵 {track['title']} — {track.get('artist', '')}\n{link}",
                            link_preview_options={"is_disabled": True},
                        ),
                        reply_markup={
                            "inline_keyboard": [
                                [{"text": "🔍", "switch_inline_query_current_chat": ""}]
                            ]
                        },
                    )
                )
        next_offset = str(page + 1) if len(tracks) > end and page + 1 < MAX_PAGES else ""
    except REQUEST_ERRORS as error:
        log.warning("Inline search failed: %s", type(error).__name__)
        results, next_offset = [], ""

    finally:
        active.discard(query.from_user.id)
    await query.answer(
        results, cache_time=15 if results else 1, is_personal=True, next_offset=next_offset
    )


@dp.chosen_inline_result()
async def inline_chosen(chosen: ChosenInlineResult):
    cache_chat = os.environ.get("INLINE_CACHE_CHAT_ID", "")
    if (
        not db.get("inline", True)
        or not cache_chat
        or not chosen.inline_message_id
        or not re.fullmatch(r"[A-Za-z0-9_-]{11}", chosen.result_id)
    ):
        return
    if chosen.from_user.id in active or len(active) >= MAX_PENDING:
        return
    track = db.media("track:" + chosen.result_id)
    if not track:
        return
    active.add(chosen.from_user.id)
    running[chosen.from_user.id] = asyncio.current_task()
    try:
        async with workers, audio_lock(chosen.result_id):
            cached = db.media("audio:" + chosen.result_id)
            if not cached:
                with tempfile.TemporaryDirectory(prefix="music-bot-") as directory:
                    path = await download(
                        f"https://www.youtube.com/watch?v={chosen.result_id}", directory
                    )
                    sent = await chosen.bot.send_audio(
                        int(cache_chat),
                        FSInputFile(path),
                        title=track["title"][:128],
                        performer=track.get("artist", "")[:128] or None,
                    )
                    cached = {**track, "file_id": sent.audio.file_id}
                    db.save_media("audio:" + chosen.result_id, cached)
            await chosen.bot.edit_message_media(
                inline_message_id=chosen.inline_message_id,
                media=InputMediaAudio(
                    media=cached["file_id"],
                    title=track["title"][:128],
                    performer=track.get("artist", "")[:128] or None,
                ),
                reply_markup=audio_keyboard(chosen.result_id, inline_bot=username),
            )
    except REQUEST_ERRORS as error:
        log.warning("Inline download failed: %s", type(error).__name__)
    finally:
        active.discard(chosen.from_user.id)
        running.pop(chosen.from_user.id, None)


@dp.message()
async def unsupported(message: Message):
    await message.answer("Пришли название, слова песни, аудио, видео или ссылку 🎶")


async def track_chat(handler, event, data):
    if isinstance(event, Message):
        # /start records the first referral before any ordinary registration.
        ref = None
        command, _, payload = (event.text or event.caption or "").partition(" ")
        payload = payload.strip()
        if not event.from_user:
            return
        if payload.startswith("ref_") and command.lower() in (
            "/start",
            f"/start@{username.lower()}",
        ):
            ref = payload[4:]
        db.touch(event.chat.id, event.chat.type, event.from_user.id, ref)
    return await handler(event, data)


async def main(check=False):
    global db, username
    load_env()
    token = os.environ.get("BOT_TOKEN", "")
    if not token or token == "PASTE_BOTFATHER_TOKEN_HERE":
        raise SystemExit("Укажи BOT_TOKEN в .env. Получи токен своего бота у @BotFather.")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise SystemExit("Установи FFmpeg и добавь ffmpeg/ffprobe в PATH.")
    try:
        admin.admins = {
            int(value.strip())
            for value in os.environ.get("ADMIN_IDS", "").split(",")
            if value.strip()
        }
        if any(user <= 0 for user in admin.admins):
            raise ValueError
    except ValueError:
        raise SystemExit("ADMIN_IDS: укажи положительные числовые ID через запятую.") from None
    cache_chat = os.environ.get("INLINE_CACHE_CHAT_ID", "")
    if cache_chat and not re.fullmatch(r"-?[1-9][0-9]{0,18}", cache_chat):
        raise SystemExit("INLINE_CACHE_CHAT_ID: укажи числовой ID чата.")
    db = Store(os.environ.get("DB_PATH") or str(Path(__file__).with_name("bot.sqlite3")))
    admin.store = db
    admin.running = running
    app = Dispatcher()
    app.include_router(admin.router)
    app.include_router(dp)
    app.message.outer_middleware(track_chat)

    async def cleanup():
        while True:
            prune_sessions()
            await asyncio.sleep(30)

    janitor = asyncio.create_task(cleanup())
    try:
        async with await create_bot(token) as bot:
            username = (await bot.get_me(request_timeout=12)).username
            if (await bot.get_webhook_info(request_timeout=12)).url:
                raise SystemExit(
                    "У бота установлен webhook. Для long polling сначала отключи его на стороне Telegram."
                )
            if check:
                print(
                    "OK: FFmpeg, FFprobe, SQLite, Telegram getMe и getWebhookInfo. Webhook отсутствует."
                )
                return
            log.info("Starting polling for @%s", username)
            await app.start_polling(
                bot,
                tasks_concurrency_limit=64,
                tasks_shutdown_timeout=10,
                close_bot_session=False,
                allowed_updates=[
                    "message",
                    "callback_query",
                    "inline_query",
                    "chosen_inline_result",
                ],
            )
    finally:
        janitor.cancel()
        await asyncio.gather(janitor, return_exceptions=True)
        db.db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    log.setLevel(logging.INFO)
    parser = argparse.ArgumentParser(description="Telegram music bot")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Проверить конфигурацию и Telegram без получения сообщений",
    )
    try:
        asyncio.run(main(parser.parse_args().check))
    except TelegramUnauthorizedError:
        raise SystemExit("Telegram отклонил BOT_TOKEN. Проверь токен у @BotFather.") from None
    except REQUEST_ERRORS as error:
        raise SystemExit(
            f"Ошибка запуска: {type(error).__name__}. Проверь базу данных, сеть и BOT_TOKEN."
        ) from None
