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
    INLINE_PAGE_SIZE,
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
    RecognitionUnavailable,
    check_media_access,
    download,
    download_video,
    extract_uploaded_audio,
    fetch_lyrics,
    proxy_blocked,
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
    caption = f"@{username}"
    kwargs = {
        "title": track["title"][:128],
        "performer": track.get("artist", "")[:128] or None,
        "caption": caption,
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
        host = urlsplit(url).hostname or ""
        if host == "tiktok.com" or host.endswith(".tiktok.com"):
            try:
                track = await recognize(str(path), directory)
                if track:
                    await recognized(sent, track, message.from_user.id, key)
            except REQUEST_ERRORS as error:
                log.warning("Automatic recognition failed: %s", type(error).__name__)


async def recognized(message, track, owner, key=None, *, fallback=None):
    title, artist = (
        str(track.get("title") or "Без названия")[:200],
        str(track.get("subtitle") or "")[:200],
    )
    edit_video = bool(key and message.video)
    key = key or secrets.token_hex(12)
    db.save_media("match:" + key, {"title": title, "artist": artist})
    credit = f"{title} — {artist}" if artist else title
    caption = f"<code>{escape(credit)}</code>\n\n@{username}"
    if edit_video:
        video = db.media("video:" + key) or {}
        if video.get("url"):
            url = escape(video["url"], quote=True)
            caption = f'<code>{escape(credit)}</code>\n\n🎧 <a href="https://t.me/{username}?start=video_id_{key}">Shazam</a> | <a href="{url}">source</a>'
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
        # A known match can be sent even when the search provider is offline.
        cached = db.matched_audio(title, artist)
        if cached:
            await send_audio(message, cached)
            return
        results = await search(f"{title} {artist}", PAGE_SIZE)
        if results:
            await send_audio(message, results[0])
            return
    except REQUEST_ERRORS as error:
        log.warning("Matched audio unavailable: %s", type(error).__name__)
    if fallback is not None:
        await fallback()
    else:
        await message.answer("Трек распознан, но аудио недоступно. Попробуй ссылки выше.")


def prune_sessions():
    now = time.monotonic()
    for key in tuple(sessions):
        if now - sessions[key]["created"] <= SESSION_TTL:
            break
        sessions.pop(key)
    while len(sessions) > 500:
        sessions.popitem(last=False)


async def show_cached(message, query, owner):
    tracks = db.cached_songs(query, PAGE_SIZE)
    if not tracks:
        if proxy_blocked("music.youtube.com"):
            await message.answer(
                "Поиск по названию недоступен из сети бота. Для распознавания пришли аудио или видео файлом до 20 МБ."
            )
            return
        await message.answer(
            "Сейчас не могу получить этот трек. Поиск в YouTube Music недоступен. Попробуй позже."
        )
        return
    key = remember(query, tracks, owner, message.chat.id)
    await message.answer("🎧 Доступны в Telegram", reply_markup=keyboard(key, tracks, 0, False))


async def show_results(message, query, owner):
    try:
        tracks = await search(query, PAGE_SIZE + 1)
    except PROVIDER_ERRORS as error:
        log.warning("YouTube Music search failed: %s", type(error).__name__)
        await show_cached(message, query, owner)
        return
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

    greeting = db.get("welcome", WELCOME)
    if (
        proxy_blocked("music.youtube.com")
        and proxy_blocked("www.tiktok.com")
        and greeting == WELCOME
    ):
        greeting = (
            "👋 Привет! Пришли голосовое, аудио или видео до 20 МБ, чтобы узнать музыку. "
            "Сейчас серверу недоступны поиск по названию и ссылки TikTok."
        )
    await message.answer(greeting)
    if admin.allowed(message):
        await message.answer("/admin — доступные команды администратора")


@dp.message(Command("help"))
async def help_message(message: Message):
    await message.answer(
        (
            "Сейчас поиск по названию недоступен.\n"
            if proxy_blocked("music.youtube.com")
            else "Напиши название песни или имя исполнителя. Выбери трек из списка.\n"
        )
        + "Для распознавания пришли запись до 20 МБ. Проверю до трёх отрывков по 12 секунд.\n"
        "/audio — извлечь звук из своего видео без распознавания\n"
        "/cancel — остановить запрос\n/privacy — обработка данных\n/id — узнать свой ID"
    )


@dp.message(Command("privacy"))
async def privacy(message: Message):
    await message.answer(
        "Команда /audio работает локально без Shazam. Текст поиска передаётся YouTube. Из аудио и видео выбираются до трёх отрывков "
        "по 12 секунд для распознавания через ShazamIO. Временные файлы удаляются после "
        "обработки. Запросы и найденные треки хранятся в памяти до часа. "
        "Ссылки обрабатываются через yt-dlp на соответствующем сайте. "
        "Название и исполнитель передаются LRCLIB для поиска текста. "
        "ID чатов и пользователей, реферальные переходы, ссылки на видео, названия, исполнители и ID медиа сохраняются в базе бота. Выбранные инлайн-треки могут попасть в служебный чат."
    )


async def execute(message, owner, operation, *, progress="🔎 Ищу музыку…"):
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
        status = await message.answer(progress)
        async with workers:
            await operation()
    except UserError as error:
        await message.answer(str(error))
    except TimeoutError:
        await message.answer("Сервис долго не отвечает. Попробуй ещё раз позже.")
    except REQUEST_ERRORS as error:
        log.warning("Request failed: %s", type(error).__name__)
        await message.answer("Не удалось завершить запрос. Попробуй позже или отправь /help.")
    finally:
        active.discard(owner)
        running.pop(owner, None)
        if status:
            try:
                await status.delete()
            except TelegramAPIError as error:
                log.debug("Cannot delete status: %s", type(error).__name__)


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp"}


def is_video(message):
    return bool(
        message.video
        or message.video_note
        or (
            message.document
            and (
                (message.document.mime_type or "").startswith("video/")
                or Path(message.document.file_name or "").suffix.lower() in VIDEO_EXTENSIONS
            )
        )
    )


@dp.message(Command("audio"))
async def audio_only(message: Message):
    upload = message if is_video(message) else message.reply_to_message
    if (
        not upload
        or not is_video(upload)
        or not upload.from_user
        or upload.from_user.id != message.from_user.id
    ):
        await message.answer(
            "Пришли видео с подписью /audio или ответь этой командой на своё видео."
        )
        return
    if upload.has_protected_content:
        await message.answer("Это видео защищено от копирования.")
        return
    await media(upload, extract_only=True)


@dp.message(F.text)
async def text(message: Message):
    query = message.text.strip()
    if query == "🔍":
        await message.answer("Отправь название, слова песни или фрагмент музыки 🎶")
        return
    # Shared posts often include hashtags or commentary around the URL.
    links = re.findall(r"https?://[^\s<>]+", query, flags=re.IGNORECASE)
    if len(links) > 1:
        await message.answer("Пришли одну ссылку на ролик за раз.")
        return
    if links:
        query = links[0].rstrip(".,!?;»")
    elif not 1 <= len(query) <= 300:
        await message.answer("Отправь запрос длиной до 300 символов.")
        return

    async def operation():
        if links:
            url = media_url(query)
            await send_video(message, url)
        else:
            await show_results(message, query, message.from_user.id)

    await execute(
        message,
        message.from_user.id,
        operation,
        progress="📹 Проверяю ролик…" if links else "🔎 Ищу музыку…",
    )


@dp.message(F.voice | F.audio | F.video | F.video_note | F.document)
async def media(message: Message, *, extract_only=False):
    attachment = (
        message.voice or message.audio or message.video or message.video_note or message.document
    )
    if (
        message.document
        and not (message.document.mime_type or "").startswith(("audio/", "video/"))
        and Path(message.document.file_name or "").suffix.lower()
        not in VIDEO_EXTENSIONS | {".m4a", ".mp3", ".ogg", ".opus", ".wav", ".flac", ".aac"}
    ):
        await message.answer("Отправь аудио или видео, пожалуйста.")
        return
    if attachment.file_size and attachment.file_size > MAX_INPUT:
        await message.answer("Файл слишком большой. Пришли фрагмент до 20 МБ.")
        return

    async def operation():
        with tempfile.TemporaryDirectory(prefix="music-bot-") as directory:
            source = Path(directory) / "input"
            try:
                remote = await message.bot.get_file(attachment.file_id, request_timeout=12)
                if remote.file_size and remote.file_size > MAX_INPUT:
                    raise UserError("Пришли фрагмент до 20 МБ.")
                if not remote.file_path:
                    raise UserError("Telegram не вернул файл. Пришли запись заново.")
                await message.bot.download_file(remote.file_path, destination=source, timeout=45)
            except UserError:
                raise
            except REQUEST_ERRORS as error:
                log.warning("Telegram file retrieval failed: %s", type(error).__name__)
                raise UserError(
                    "Не удалось получить файл из Telegram. Пришли запись заново, до 20 МБ."
                ) from None
            size = source.stat().st_size
            if not size or (remote.file_size and size != remote.file_size):
                raise UserError("Файл загрузился не полностью. Пришли его ещё раз.")
            if size > MAX_INPUT:
                raise UserError("Пришли фрагмент до 20 МБ.")

            async def soundtrack(reason=""):
                output = await extract_uploaded_audio(source, directory)
                await message.answer_audio(
                    FSInputFile(output), title="Звук из видео", caption=reason or "Звук из видео"
                )

            if extract_only:
                await soundtrack()
                return

            can_extract = (
                is_video(message)
                and not message.has_protected_content
                and message.chat.type == "private"
            )
            try:
                track = await recognize(str(source), directory)
            except RecognitionUnavailable:
                if not can_extract:
                    raise
                await soundtrack("Распознавание недоступно. Это звук из твоего видео.")
                return
            if not track:
                if can_extract:
                    await soundtrack("Не удалось определить песню. Это звук из твоего видео.")
                else:
                    await message.answer("Не узнал музыку 😔 Пришли фрагмент, где её слышно чётче.")
                return
            if can_extract:
                await recognized(message, track, message.from_user.id, fallback=soundtrack)
            else:
                await recognized(message, track, message.from_user.id)

    await execute(
        message,
        message.from_user.id,
        operation,
        progress="🎧 Извлекаю звук…" if extract_only else "🎧 Распознаю музыку…",
    )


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
                try:
                    tracks = await search(query, PAGE_SIZE + 1)
                except PROVIDER_ERRORS:
                    await show_cached(call.message, query, call.from_user.id)
                    return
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
            try:
                found = await search(session["query"], end + 1)
            except PROVIDER_ERRORS:
                await call.message.answer(
                    "Сейчас не получается загрузить следующую страницу. Уже найденные треки остались выше."
                )
                return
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
        start = page * INLINE_PAGE_SIZE
        end = start + INLINE_PAGE_SIZE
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
            if check or os.getenv("CODEX_PROXY_CERT"):
                access = await check_media_access()
                for host, state in access.items():
                    log.info("Media access: %s — %s", host, state)
                if check:
                    print("OK: FFmpeg, FFprobe, SQLite и Telegram. Webhook отсутствует.")
                    if not all(state.startswith(("HTTP 2", "HTTP 3")) for state in access.values()):
                        raise SystemExit("Проверь доступ к медиасервисам. См. результаты выше.")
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
    logging.getLogger("services").setLevel(logging.INFO)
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
