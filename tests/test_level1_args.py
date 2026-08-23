"""Level 1 command line construction.

The whole product rests on yt-dlp flags being correct, and a typo in a flag is
invisible until a user hits it. The last test actually runs the real binary so
that an unknown option fails here rather than in front of a user.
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
from vidpipe.events import EventBus  # noqa: E402
from vidpipe.levels.base import LevelContext, safe_filename  # noqa: E402
from vidpipe.levels.level1_ytdlp import Level1Ytdlp  # noqa: E402
from vidpipe.telemetry import Telemetry  # noqa: E402

YTDLP = shutil.which("yt-dlp")


def level(overrides=None) -> Level1Ytdlp:
    cfg = Config.from_dict(overrides or {})
    ctx = LevelContext(
        cfg=cfg, client=None, pool=None, events=EventBus(),
        telemetry=Telemetry(None, enabled=False),
        workdir=Path(tempfile.gettempdir()) / "vidpipe-test",
    )
    return Level1Ytdlp(ctx, None)


def args_for(overrides=None):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        return level(overrides).build_args(
            "http://127.0.0.1:9/video", root / "out", root / "temp", root / "final-path.txt"
        )


class TestFormatSelector(unittest.TestCase):
    def test_best_prefers_video_plus_audio(self) -> None:
        selector = level({"quality": "best"}).format_selector()
        self.assertIn("+ba", selector.replace(" ", ""))

    def test_quality_cap_is_applied(self) -> None:
        self.assertIn("1080", level({"quality": "1080p"}).format_selector())

    def test_audio_only(self) -> None:
        selector = level({"quality": "audio"}).format_selector()
        self.assertTrue(selector.startswith("ba"), selector)

    def test_selector_always_has_a_fallback(self) -> None:
        self.assertIn("/", level({"quality": "720p"}).format_selector())


class TestArgs(unittest.TestCase):
    def test_progress_is_machine_readable(self) -> None:
        args = args_for()
        self.assertIn("--progress-template", args)
        self.assertTrue(any("VPPROG" in item for item in args))

    def test_final_path_is_reported_back(self) -> None:
        args = args_for()
        self.assertIn("--print-to-file", args)
        self.assertTrue(any("after_move:filepath" in item for item in args))

    def test_subtitles_on_by_default(self) -> None:
        args = args_for()
        self.assertIn("--write-subs", args)
        self.assertIn("--sub-langs", args)
        self.assertIn("--embed-chapters", args)

    def test_subtitles_can_be_switched_off(self) -> None:
        args = args_for({"subtitles": {"enabled": False}})
        self.assertNotIn("--write-subs", args)
        self.assertNotIn("--write-auto-subs", args)

    def test_auto_subs_flag_follows_config(self) -> None:
        self.assertIn("--write-auto-subs", args_for({"subtitles": {"auto_generated": True}}))
        self.assertNotIn("--write-auto-subs", args_for({"subtitles": {"auto_generated": False}}))

    def test_throttle_is_passed_to_ytdlp(self) -> None:
        args = args_for({"network": {"workers": 3}})
        self.assertIn("--concurrent-fragments", args)
        self.assertIn("3", args)

    def test_rate_limit_is_passed_when_set(self) -> None:
        args = args_for({"network": {"max_bytes_per_second": 500000}})
        self.assertIn("--limit-rate", args)

    def test_no_rate_limit_flag_when_unlimited(self) -> None:
        self.assertNotIn("--limit-rate", args_for({"network": {"max_bytes_per_second": 0}}))

    def test_url_is_last(self) -> None:
        args = args_for()
        self.assertEqual(args[-1], "http://127.0.0.1:9/video")

    def test_no_site_specific_flags(self) -> None:
        joined = " ".join(args_for()).lower()
        for word in ("youtube", "vimeo", "tiktok", "cookies-from-browser"):
            self.assertNotIn(word, joined, "Level 1 must stay generic and credential-free")


class TestFilenames(unittest.TestCase):
    def test_windows_illegal_characters(self) -> None:
        self.assertNotIn(":", safe_filename('A: b/c*d?"e<f>g|h'))

    def test_reserved_device_names(self) -> None:
        self.assertNotEqual(safe_filename("CON").upper(), "CON")

    def test_trailing_dots_and_spaces(self) -> None:
        cleaned = safe_filename("talk... ")
        self.assertFalse(cleaned.endswith((".", " ")))

    def test_empty_falls_back(self) -> None:
        self.assertTrue(safe_filename("", fallback="video"))

    def test_length_is_bounded(self) -> None:
        self.assertLessEqual(len(safe_filename("x" * 500)), 120)


@unittest.skipUnless(YTDLP, "yt-dlp not installed")
class TestAgainstRealBinary(unittest.TestCase):
    def test_every_flag_is_understood(self) -> None:
        """Runs the real yt-dlp: an unknown option must fail here, not for a user."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = level().build_args(
                "http://127.0.0.1:9/nonexistent", root / "out", root / "temp",
                root / "final-path.txt",
            )
            result = subprocess.run(
                [YTDLP, "--ignore-config", "--simulate", *args],
                capture_output=True, text=True, timeout=120,
            )
            stderr = result.stderr.lower()
            for phrase in ("no such option", "unrecognized arguments", "not allowed with argument"):
                self.assertNotIn(phrase, stderr, result.stderr[-400:])

    def test_version_is_reportable(self) -> None:
        result = subprocess.run([YTDLP, "--version"], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0)
        self.assertTrue(result.stdout.strip())


if __name__ == "__main__":
    unittest.main()
