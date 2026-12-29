import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

from services import command, recognize


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_timeout(self):
        with self.assertRaises(TimeoutError):
            await command(sys.executable, "-c", "import time; time.sleep(20)", timeout=0.2)

    async def test_command_does_not_leak_stderr(self):
        with self.assertRaisesRegex(RuntimeError, "^media_service_failed$"):
            await command(sys.executable, "-c", "import sys; sys.exit('private URL')")

    async def test_real_ffmpeg_converts_and_trims_noise(self):
        with tempfile.TemporaryDirectory() as directory:
            for ext in ("ogg", "mp4", "wav"):
                with self.subTest(ext=ext):
                    source = Path(directory) / ("input." + ext)
                    await command(
                        "ffmpeg",
                        "-v",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "anoisesrc=r=16000:seed=123",
                        "-t",
                        "14",
                        source,
                    )
                    with patch("services.Shazam") as shazam:
                        shazam.return_value.recognize = AsyncMock(return_value={"matches": []})
                        self.assertIsNone(await recognize(source, directory))
                        shazam.return_value.recognize.assert_awaited_once()
                    with wave.open(str(Path(directory) / "fragment.wav")) as fragment:
                        self.assertEqual(fragment.getnchannels(), 1)
                        self.assertEqual(fragment.getframerate(), 44100)
                        self.assertEqual(fragment.getnframes(), 12 * 44100)

    async def test_decode_failure_explains_audio_requirement(self):
        from core import UserError
        from services import MediaCommandError

        with (
            patch("services.command", side_effect=MediaCommandError),
            self.assertRaisesRegex(UserError, "звук"),
        ):
            await recognize("input", ".")

    async def test_shazam_error_is_not_an_empty_match(self):
        from core import UserError

        with (
            patch("services.recording_duration", return_value=10),
            patch("services.extract_sample", return_value=True),
            patch("services.Shazam") as provider,
        ):
            provider.return_value.recognize = AsyncMock(return_value={"error": True})
            with self.assertRaisesRegex(UserError, "ответ"):
                await recognize("input", ".")

    async def test_silent_intro_is_skipped_in_telegram_video(self):
        with tempfile.TemporaryDirectory() as directory:
            video = Path(directory) / "clip.mp4"
            await command(
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=black:size=64x64:rate=5:duration=30",
                "-f",
                "lavfi",
                "-i",
                "anoisesrc=duration=15:seed=25",
                "-af",
                "adelay=15000:all=1",
                "-c:v",
                "mpeg4",
                video,
            )
            source = video.rename(Path(directory) / "input")
            track = {"title": "Test", "subtitle": "Test artist"}
            with patch("services.Shazam") as shazam:
                shazam.return_value.recognize = AsyncMock(return_value={"track": track})
                self.assertEqual(await recognize(source, directory), track)
                shazam.return_value.recognize.assert_awaited_once()

    async def test_last_segment_can_match_after_no_match_and_signature_failure(self):
        from shazamio_core import SignatureError

        with (
            patch("services.recording_duration", return_value=60),
            patch("services.extract_sample", return_value=True) as extract,
            patch("services.Shazam") as provider,
        ):
            provider.return_value.recognize = AsyncMock(
                side_effect=[
                    {"matches": []},
                    SignatureError("bad sample"),
                    {"track": {"title": "Found"}},
                ]
            )
            result = await recognize("input", ".")
            self.assertEqual(result["title"], "Found")
            self.assertEqual([call.args[-1] for call in extract.await_args_list], [0, 24, 48])

    async def test_proxy_refusal_does_not_start_downloader(self):
        from core import UserError
        from services import download_video

        with (
            patch("services.proxy_blocked", return_value=True),
            patch("services.ytdlp") as downloader,
            self.assertRaisesRegex(UserError, "TikTok"),
        ):
            await download_video("https://www.tiktok.com/@test/video/1234", ".")
        downloader.assert_not_awaited()
