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

    async def test_real_ffmpeg_converts_and_trims_silence(self):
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
                        "anullsrc=r=16000:cl=stereo",
                        "-t",
                        "14",
                        source,
                    )
                    with patch("services.Shazam") as shazam:
                        shazam.return_value.recognize = AsyncMock(return_value={})
                        self.assertIsNone(await recognize(source, directory))
                        shazam.return_value.recognize.assert_awaited_once()
                    with wave.open(str(Path(directory) / "fragment.wav")) as fragment:
                        self.assertEqual(fragment.getnchannels(), 1)
                        self.assertEqual(fragment.getframerate(), 44100)
                        self.assertEqual(fragment.getnframes(), 12 * 44100)
