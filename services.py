"""Media providers and bounded subprocess execution."""

import asyncio
import logging
import os
import signal
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from pathlib import Path

import aiohttp
import requests
from shazamio import Shazam
from shazamio.exceptions import BadParseData, FailedDecodeJson
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError

from core import MAX_OUTPUT, UserError, media_url, normalize

# Providers may fail on transport, decoding, or a changed response shape.
PROVIDER_ERRORS = (
    YTMusicError,
    requests.RequestException,
    aiohttp.ClientError,
    BadParseData,
    FailedDecodeJson,
    OSError,
    RuntimeError,
    ValueError,
    LookupError,
    TypeError,
)


# A cancelled coroutine cannot interrupt requests. Keep slow provider calls
# out of the event loop's default pool (also used for DNS and file I/O).
_provider_pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="ytmusic")


async def provider_call(fn):
    future = asyncio.get_running_loop().run_in_executor(_provider_pool, fn)
    return await asyncio.wait_for(future, timeout=30)


async def command(*args, timeout=120):
    process = await asyncio.create_subprocess_exec(
        *map(str, args),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        start_new_session=os.name == "posix",
        env={k: v for k, v in os.environ.items() if k != "BOT_TOKEN"},
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError):
        # yt-dlp can spawn FFmpeg. Stop the whole job before deleting its files.
        with suppress(ProcessLookupError):
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            elif process.returncode is None:
                process.kill()
        await process.communicate()
        raise
    if process.returncode:
        # Provider output can contain private URLs; never echo it to chat or logs.
        raise RuntimeError("media_service_failed")
    return stdout.decode("utf-8", errors="replace")


async def ytdlp(*args):
    return await command(
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--quiet",
        "--no-progress",
        "--no-playlist",
        "--playlist-items",
        "1",
        "--no-cache-dir",
        "--no-plugin-dirs",
        "--socket-timeout",
        "15",
        "--retries",
        "1",
        "--fragment-retries",
        "1",
        *args,
        timeout=180,
    )


async def search(query, count):
    def fetch():
        with requests.Session() as session:
            session.request = partial(session.request, timeout=20)
            data = YTMusic(requests_session=session).search(query, filter="songs", limit=count)
            return normalize(data)[:count]

    return await provider_call(fetch)


async def download(url, directory):
    await ytdlp(
        "--max-filesize",
        "49M",
        "--match-filters",
        "!is_live & duration <= 1200",
        "-f",
        "bestaudio/best",
        "-x",
        "--audio-format",
        "mp3",
        "--audio-quality",
        "128K",
        "-o",
        str(Path(directory) / "audio.%(ext)s"),
        "--",
        media_url(url),
    )
    path = Path(directory) / "audio.mp3"
    if not path.exists() or not 0 < path.stat().st_size <= MAX_OUTPUT:
        raise UserError(
            "Не удалось получить аудио до 49 МБ. Попробуй другой трек или отправь короткий фрагмент."
        )
    return path


async def download_video(url, directory):
    await ytdlp(
        "--max-filesize",
        "49M",
        "--match-filters",
        "!is_live & duration <= 1200",
        "-f",
        "bv*[ext=mp4][height<=720]+ba[ext=m4a]/b[ext=mp4]/best",
        "--merge-output-format",
        "mp4",
        "--remux-video",
        "mp4",
        "-o",
        str(Path(directory) / "video.%(ext)s"),
        "--",
        media_url(url),
    )
    path = Path(directory) / "video.mp4"
    if not path.exists() or not 0 < path.stat().st_size <= MAX_OUTPUT:
        raise UserError("Не удалось скачать видео до 49 МБ.")
    return path


async def fetch_lyrics(track):
    def youtube_lyrics():
        with requests.Session() as session:
            session.request = partial(session.request, timeout=15)
            service = YTMusic(requests_session=session)
            watch = service.get_watch_playlist(videoId=track["id"])
            lyrics_id = watch.get("lyrics")
            return (service.get_lyrics(lyrics_id) or {}).get("lyrics") if lyrics_id else None

    try:
        lyrics = await provider_call(youtube_lyrics)
        if lyrics:
            return lyrics
    except PROVIDER_ERRORS as error:
        logging.getLogger(__name__).debug("Lyrics fallback: %s", type(error).__name__)
    params = {"track_name": track["title"], "artist_name": track.get("artist", "")}
    async with (
        aiohttp.ClientSession(
            trust_env=True,
            timeout=aiohttp.ClientTimeout(total=20),
            headers={"User-Agent": "MusicBot/1.0"},
        ) as client,
        client.get("https://lrclib.net/api/get", params=params) as response,
    ):
        if response.status == 404:
            return None
        response.raise_for_status()
        data = await response.json()
        return data.get("plainLyrics")


async def recognize(source, directory):
    clip = Path(directory) / "fragment.wav"
    await command(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,mp3,wav,flac,aac,amr,avi,mpeg,mpegts,asf,aiff,opus",
        "-i",
        source,
        "-t",
        "12",
        "-vn",
        "-ac",
        "1",
        "-ar",
        "44100",
        clip,
        timeout=30,
    )
    result = await asyncio.wait_for(
        Shazam().recognize(str(clip), proxy=os.environ.get("HTTPS_PROXY")), timeout=45
    )
    track = result.get("track") if isinstance(result, dict) else None
    return track if isinstance(track, dict) and track.get("title") else None
