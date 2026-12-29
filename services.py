"""Media providers and bounded subprocess execution."""

import asyncio
import logging
import math
import os
import signal
import sys
import time
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
import requests
from shazamio import Shazam
from shazamio.exceptions import BadParseData, FailedDecodeJson
from shazamio_core import SignatureError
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


class MediaCommandError(RuntimeError):
    """A media subprocess exited unsuccessfully."""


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
        raise MediaCommandError("media_service_failed")
    return stdout.decode("utf-8", errors="replace")


CHECK_HOSTS = ("www.tiktok.com", "music.youtube.com", "www.youtube.com")
_proxy_denials = {}


async def probe_host(host):
    # Only a CONNECT refusal means the proxy blocked this host. Website-level
    # errors (including HEAD not supported) do not establish a network block.
    try:
        async with (
            aiohttp.ClientSession(trust_env=True, timeout=aiohttp.ClientTimeout(total=4)) as client,
            client.head(f"https://{host}/", allow_redirects=False) as response,
        ):
            _proxy_denials.pop(host, None)
            return f"HTTP {response.status}"
    except aiohttp.ClientHttpProxyError as error:
        if error.status == 403:
            _proxy_denials[host] = time.monotonic() + 60
        return f"proxy {error.status}"
    except (aiohttp.ClientError, TimeoutError) as error:
        return type(error).__name__


async def check_media_access():
    results = await asyncio.gather(*(probe_host(host) for host in CHECK_HOSTS))
    return dict(zip(CHECK_HOSTS, results, strict=True))


def proxy_blocked(host):
    return _proxy_denials.get(host, 0) > time.monotonic()


async def check_video_access(url):
    host = urlsplit(url).hostname
    if host not in (
        "www.tiktok.com",
        "tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
        "www.youtube.com",
    ):
        return
    if not proxy_blocked(host) and os.getenv("CODEX_PROXY_CERT"):
        await probe_host(host)
    if proxy_blocked(host):
        site = "YouTube" if host == "www.youtube.com" else "TikTok"
        raise UserError(
            f"У бота нет доступа к {site}. Пришли сам ролик в Telegram как видео или файл до 20 МБ, и я попробую узнать музыку."
        )


async def ytdlp(*args):
    try:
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
    except MediaCommandError:
        logging.getLogger(__name__).warning("yt-dlp failed")
        raise UserError(
            "Не удалось загрузить медиа по ссылке. Сайт может быть недоступен с сервера бота. "
            "Для распознавания отправь видео или аудио сюда файлом до 20 МБ."
        ) from None


async def search(query, count):
    if proxy_blocked("music.youtube.com"):
        raise UserError("Серверу недоступен YouTube Music.")

    def fetch():
        with requests.Session() as session:
            session.request = partial(session.request, timeout=20)
            data = YTMusic(requests_session=session).search(query, filter="songs", limit=count)
            return normalize(data)[:count]

    try:
        return await provider_call(fetch)
    except requests.exceptions.ProxyError as error:
        if "403" in str(error):
            _proxy_denials["music.youtube.com"] = time.monotonic() + 60
        raise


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
    url = media_url(url)
    await check_video_access(url)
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


class RecognitionUnavailable(UserError):
    """Sound is present, but the external recognition provider could not answer."""


CLIP_LENGTH = 12
INPUT_OPTIONS = (
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,ogg,mp3,wav,flac,aac,amr,avi,mpeg,mpegts,asf,aiff,opus",
)
log = logging.getLogger(__name__)


def sample_positions(duration):
    # Keep the first sample, then look beyond intros and spoken passages.
    if not math.isfinite(duration) or duration < CLIP_LENGTH + 4:
        return [0]
    last = duration - CLIP_LENGTH
    if last < 10:
        return [0, last]
    return [0, last / 2, last]


async def recording_duration(source):
    try:
        value = await command(
            "ffprobe",
            "-v",
            "error",
            *INPUT_OPTIONS,
            "-select_streams",
            "a:0",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            source,
            timeout=5,
        )
        return float(value)
    except (MediaCommandError, ValueError, TimeoutError):
        # Some valid voice notes do not report duration.
        return 0


async def extract_sample(source, clip, offset):
    await command(
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-y",
        *INPUT_OPTIONS,
        "-ss",
        str(offset),
        "-i",
        source,
        "-map",
        "0:a:0",
        "-t",
        str(CLIP_LENGTH),
        "-vn",
        "-ac",
        "1",
        "-ar",
        "44100",
        "-c:a",
        "pcm_s16le",
        clip,
        timeout=12,
    )
    with wave.open(str(clip), "rb") as sample:
        if sample.getnframes() < sample.getframerate():
            return False
        data = array("h", sample.readframes(sample.getnframes()))
    if sys.byteorder != "little":
        data.byteswap()
    return max(data, default=0) > 16 or min(data, default=0) < -16


async def recognize(source, directory):
    try:
        async with asyncio.timeout(45):
            return await recognize_samples(source, Path(directory) / "fragment.wav")
    except TimeoutError:
        raise RecognitionUnavailable(
            "Распознавание заняло слишком много времени. Попробуй короткую запись."
        ) from None


async def recognize_samples(source, clip):
    positions = sample_positions(await recording_duration(source))
    service = Shazam(segment_duration_seconds=CLIP_LENGTH)
    valid_responses = 0
    decoded = False
    for index, offset in enumerate(positions, 1):
        try:
            audible = await extract_sample(source, clip, offset)
            decoded = True
        except (MediaCommandError, wave.Error, EOFError, TimeoutError) as error:
            log.warning("Decode failed on sample %d: %s", index, type(error).__name__)
            continue
        if not audible:
            continue
        try:
            result = await asyncio.wait_for(
                service.recognize(str(clip), proxy=os.environ.get("HTTPS_PROXY")), timeout=15
            )
        except SignatureError:
            log.warning("Fingerprint unavailable on sample %d", index)
            continue
        except PROVIDER_ERRORS as error:
            log.warning("Shazam failed: %s", type(error).__name__)
            raise RecognitionUnavailable(
                "Сервис распознавания временно недоступен. Попробуй позже."
            ) from None
        track = result.get("track") if isinstance(result, dict) else None
        if isinstance(track, dict) and track.get("title"):
            log.info("Shazam matched sample %d", index)
            return track
        if not isinstance(result, dict) or result.get("matches") != []:
            raise RecognitionUnavailable(
                "Сервис распознавания вернул неожиданный ответ. Попробуй позже."
            )
        valid_responses += 1
    if not decoded:
        raise UserError("Не удалось прочитать звук. Отправь аудио или видео со звуковой дорожкой.")
    if not valid_responses:
        raise UserError(
            "Не хватает звука для распознавания. Пришли 10–20 секунд, где слышна музыка."
        )
    log.info("Shazam returned no match for %d sample(s)", valid_responses)
    return None


async def extract_uploaded_audio(source, directory):
    """Export the supplied video's own soundtrack without a network request."""
    output = Path(directory) / "soundtrack.mp3"
    try:
        await command(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            *INPUT_OPTIONS,
            "-i",
            source,
            "-map",
            "0:a:0",
            "-map_metadata",
            "-1",
            "-vn",
            "-ac",
            "2",
            "-ar",
            "44100",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "128k",
            "-fs",
            str(MAX_OUTPUT),
            output,
            timeout=45,
        )
    except MediaCommandError:
        raise UserError(
            "Не удалось извлечь звук. Проверь, есть ли у видео звуковая дорожка."
        ) from None
    if not output.exists() or not 0 < output.stat().st_size < MAX_OUTPUT:
        raise UserError("Не удалось уместить звук в 49 МБ. Пришли ролик покороче.")
    return output
