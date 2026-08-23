"""Dropped subtitles must be reported, and a hung mux must fail, not hang."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe import media
from vidpipe.config import Config, MuxConfig
from vidpipe.errors import MuxError
from vidpipe.levels.level1_ytdlp import sidecar_language
from vidpipe.media import SubTrack, assemble_timeout_seconds, run_ffmpeg
from vidpipe.pipeline import Pipeline
from vidpipe.telemetry import Telemetry


class SidecarLanguageTests(unittest.TestCase):
    """`movie.1080p.vtt` is not language "1080p"."""

    def test_real_language_codes_are_kept(self):
        for stem, lang in [
            ("movie.en", "en"),
            ("movie.rus", "rus"),
            ("My.Movie.2024.pt-BR", "pt-BR"),
            ("clip.en_US", "en_US"),
        ]:
            self.assertEqual(sidecar_language(stem), lang)

    def test_dotted_title_fragments_are_not_languages(self):
        for stem in ["movie.1080p", "My.Movie.2024", "clip.final", "clip.2024", "movie"]:
            self.assertEqual(sidecar_language(stem), "und", stem)


class RecordingBus:
    def __init__(self):
        self.events = []

    def publish(self, type, **payload):
        self.events.append((type, payload))
        return {}


class UsableSubsReportingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved_xdg = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.root / "xdg")

    def tearDown(self):
        if self._saved_xdg is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self._saved_xdg
        self.tmp.cleanup()

    def _pipeline(self, bus):
        cfg = Config.from_dict({"output_dir": str(self.root / "out"),
                                "update": {"channel": "off"}})
        return Pipeline(cfg, events=bus, telemetry=Telemetry(None, enabled=False))

    def test_drops_are_returned_and_announced(self):
        good = self.root / "ok.vtt"
        good.write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n", encoding="utf-8")
        empty = self.root / "empty.vtt"
        empty.write_bytes(b"")
        # A vanished download, not garbage bytes: ffprobe is free to *accept*
        # random bytes as some raw format, but a missing file must be a drop.
        missing = self.root / "missing.vtt"
        bus = RecordingBus()
        usable, dropped = self._pipeline(bus)._usable_subs([
            SubTrack(good, "en"), SubTrack(empty, "ru"), SubTrack(missing, "uk"),
        ])
        self.assertEqual([track.language for track in usable], ["en"])
        self.assertEqual(dropped, ["ru", "uk"])
        warnings = [payload for kind, payload in bus.events if kind == "warning"]
        self.assertEqual(len(warnings), 2)
        self.assertIn("ru", warnings[0]["message"])

    def test_a_clean_list_reports_nothing(self):
        good = self.root / "ok.vtt"
        good.write_text("WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n", encoding="utf-8")
        bus = RecordingBus()
        usable, dropped = self._pipeline(bus)._usable_subs([SubTrack(good, "en")])
        self.assertEqual(len(usable), 1)
        self.assertEqual(dropped, [])
        self.assertEqual(bus.events, [])


class AssembleTimeoutTests(unittest.TestCase):
    def test_the_budget_scales_with_input_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            small = Path(tmp) / "a.bin"
            small.write_bytes(b"x" * 10)
            self.assertEqual(assemble_timeout_seconds(small), 600.0)
            big = Path(tmp) / "big.bin"
            with big.open("wb") as handle:
                handle.truncate(3_000_000_000)  # sparse: instant on this filesystem
            self.assertEqual(assemble_timeout_seconds(big), 3000.0)
            huge = Path(tmp) / "huge.bin"
            with huge.open("wb") as handle:
                handle.truncate(100_000_000_000)
            self.assertEqual(assemble_timeout_seconds(huge), 14400.0)

    def test_missing_and_absent_inputs_still_get_the_floor(self):
        self.assertEqual(assemble_timeout_seconds(None, Path("/definitely/not/here")), 600.0)

    def test_a_hung_ffmpeg_fails_instead_of_hanging(self):
        with tempfile.TemporaryDirectory() as tmp:
            sleeper = Path(tmp) / "ffmpeg-sleep"
            sleeper.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
            sleeper.chmod(0o755)
            started = time.monotonic()
            with self.assertRaises(MuxError) as ctx:
                run_ffmpeg(["-i", "x"], ffmpeg=str(sleeper), timeout=1.0)
            self.assertLess(time.monotonic() - started, 10)
            self.assertIn("timed out", ctx.exception.detail)
            self.assertIn("took too long", ctx.exception.user_message)

    def _assemble_with(self, run_side_effect):
        calls = []

        def recording_run(args, ffmpeg=None, timeout=None):
            calls.append(timeout)
            if run_side_effect is not None:
                run_side_effect(len(calls))
            return ""

        fake_probe = SimpleNamespace(video_codec="h264", audio_codec="aac", has_audio=True)
        fake_result = SimpleNamespace(
            summary=lambda: {"ok": True}, subtitle_count=0, has_audio=True,
        )
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        with mock.patch.object(media, "probe", return_value=fake_probe), \
             mock.patch.object(media, "run_ffmpeg", recording_run), \
             mock.patch.object(media, "verify_output", return_value=fake_result):
            media.assemble(
                video=root / "v.mp4", audio=None, subs=[], chapters=[],
                out_base=root / "out" / "clip", cfg=MuxConfig(), workdir=root,
            )
        tmp.cleanup()
        return calls

    def test_assemble_passes_a_timeout_to_ffmpeg(self):
        self.assertEqual(self._assemble_with(None), [600.0])

    def test_the_reencode_retry_keeps_the_timeout(self):
        def boom_once(attempt):
            if attempt == 1:
                raise MuxError("boom")

        self.assertEqual(self._assemble_with(boom_once), [600.0, 600.0])


if __name__ == "__main__":
    unittest.main()
