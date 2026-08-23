"""ffmpeg assembly: the fix for the dominant novice failure.

Every test here uses real ffmpeg output, because a mocked mux proves nothing
about whether the delivered file has sound.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import Config  # noqa: E402
from vidpipe.errors import SilentFileError  # noqa: E402
from vidpipe.media import SubTrack, assemble, probe, verify_output  # noqa: E402

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

VTT = """WEBVTT

00:00:00.000 --> 00:00:02.000
hello
"""


def ffmpeg(*args: str) -> None:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-600:])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not on PATH")
class TestAssemble(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="vidpipe-mux-"))
        cls.video = cls.tmp / "video.mp4"
        cls.audio = cls.tmp / "audio.m4a"
        cls.muxed = cls.tmp / "muxed.mp4"
        cls.subs = cls.tmp / "en.vtt"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=192x108:rate=10", "-t", "2",
               "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(cls.video))
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-c:a", "aac", str(cls.audio))
        ffmpeg("-i", str(cls.video), "-i", str(cls.audio), "-c", "copy", str(cls.muxed))
        cls.subs.write_text(VTT, encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def cfg(self, **overrides):
        data = {"mux": overrides} if overrides else {}
        return Config.from_dict(data).mux

    def test_separate_tracks_produce_audio(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            result = assemble(
                video=self.video, audio=self.audio, out_base=Path(work) / "out",
                cfg=self.cfg(), workdir=Path(work),
            )
            self.assertTrue(result.probe.has_audio)
            self.assertTrue(result.probe.has_video)
            self.assertEqual(result.plan.audio_action, "copy")
            self.assertTrue(result.path.exists())

    def test_container_choice_is_respected(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            result = assemble(
                video=self.video, audio=self.audio, out_base=Path(work) / "out",
                cfg=self.cfg(container="mp4"), workdir=Path(work),
            )
            self.assertEqual(result.path.suffix, ".mp4")
            self.assertTrue(result.probe.has_audio)

    def test_subtitles_are_embedded_in_mkv(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            result = assemble(
                video=self.video, audio=self.audio,
                subs=[SubTrack(path=self.subs, language="en", name="English")],
                out_base=Path(work) / "out", cfg=self.cfg(container="mkv"),
                workdir=Path(work),
            )
            self.assertIn(result.plan.subtitle_mode, ("copy", "mov_text"))
            self.assertGreaterEqual(result.probe.subtitle_count, 1)

    def test_already_muxed_input_is_not_broken(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            result = assemble(
                video=self.muxed, audio=None, out_base=Path(work) / "out",
                cfg=self.cfg(), workdir=Path(work),
            )
            self.assertTrue(result.probe.has_audio)


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not on PATH")
class TestVerify(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = Path(tempfile.mkdtemp(prefix="vidpipe-verify-"))
        cls.silent = cls.tmp / "silent.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=192x108:rate=10", "-t", "1",
               "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(cls.silent))

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_probe_reports_no_audio(self) -> None:
        self.assertFalse(probe(self.silent).has_audio)

    def test_strict_mode_blocks_silent_delivery(self) -> None:
        with self.assertRaises(SilentFileError):
            verify_output(self.silent, expect_audio=True, strict=True)

    def test_opt_out_allows_silent_delivery(self) -> None:
        result = verify_output(self.silent, expect_audio=True, strict=False)
        self.assertFalse(result.has_audio)

    def test_video_only_expectation_passes(self) -> None:
        result = verify_output(self.silent, expect_audio=False)
        self.assertTrue(result.has_video)

    def test_zero_byte_file_is_rejected(self) -> None:
        empty = self.tmp / "empty.mp4"
        empty.write_bytes(b"")
        with self.assertRaises(Exception):
            verify_output(empty, expect_audio=False)


if __name__ == "__main__":
    unittest.main()
