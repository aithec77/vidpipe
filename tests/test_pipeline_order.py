"""Level order, hard stops, and the silent-file gate at the pipeline seam.

The levels themselves are replaced with fakes here on purpose: what is under
test is the end-to-end owner's policy, not yt-dlp or a parser.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe import pipeline as pipeline_mod  # noqa: E402
from vidpipe.config import Config  # noqa: E402
from vidpipe.errors import DrmProtectedError, NoMediaFoundError, PaywallError  # noqa: E402
from vidpipe.events import EventBus  # noqa: E402
from vidpipe.levels.base import LevelOutcome  # noqa: E402
from vidpipe.pipeline import Pipeline  # noqa: E402
from vidpipe.telemetry import Telemetry  # noqa: E402

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
CALLS: list = []


def ffmpeg(*args: str) -> None:
    result = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                            capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-500:])


def make_level(level: int, behaviour):
    """Build a fake level class that records the call and then does `behaviour`."""

    class Fake:
        def __init__(self, ctx, manager=None) -> None:
            self.ctx = ctx

        def run(self, url, staging):
            CALLS.append(level)
            return behaviour(url, Path(staging))

        def repair_audio(self, url, out_dir):
            return None

        @property
        def available(self):
            return True

    return Fake


def fails(exc):
    def behaviour(url, staging):
        raise exc
    return behaviour


def delivers(path_factory, **outcome_kwargs):
    def behaviour(url, staging):
        staging.mkdir(parents=True, exist_ok=True)
        path = path_factory(staging)
        return LevelOutcome(level=outcome_kwargs.pop("level", 1), path=path,
                            already_muxed=True, title="clip", **outcome_kwargs)
    return behaviour


class Base(unittest.TestCase):
    def setUp(self) -> None:
        CALLS.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self._saved = (pipeline_mod.Level1Ytdlp, pipeline_mod.Level2Generic,
                       pipeline_mod.Level3Sniffer)

    def tearDown(self) -> None:
        (pipeline_mod.Level1Ytdlp, pipeline_mod.Level2Generic,
         pipeline_mod.Level3Sniffer) = self._saved
        self.tmp.cleanup()

    def pipeline(self, **overrides) -> Pipeline:
        data = {"output_dir": str(self.root / "out")}
        data.update(overrides)
        cfg = Config.from_dict(data)
        return Pipeline(cfg, events=EventBus(), telemetry=Telemetry(None, enabled=False),
                        manager=object(), work_root=self.root / "work")

    def install(self, one=None, two=None, three=None) -> None:
        if one:
            pipeline_mod.Level1Ytdlp = make_level(1, one)
        if two:
            pipeline_mod.Level2Generic = make_level(2, two)
        if three:
            pipeline_mod.Level3Sniffer = make_level(3, three)


class TestPlannedOrder(Base):
    def test_default_skips_the_browser(self) -> None:
        self.assertEqual(self.pipeline().planned_order(), [1, 2])

    def test_sniffer_opt_in_adds_level_three_last(self) -> None:
        order = self.pipeline(sniffer={"enabled": True},
                             pipeline={"order": [1, 2, 3]}).planned_order()
        self.assertEqual(order, [1, 2, 3])

    def test_disabled_sniffer_is_dropped_even_if_ordered(self) -> None:
        order = self.pipeline(pipeline={"order": [1, 2, 3]}).planned_order()
        self.assertNotIn(3, order)

    def test_explicit_override_wins(self) -> None:
        self.assertEqual(self.pipeline().planned_order(only_level=2), [2])


class TestFallback(Base):
    def test_level_two_runs_after_level_one_finds_nothing(self) -> None:
        self.install(one=fails(NoMediaFoundError("nothing")),
                     two=fails(NoMediaFoundError("nothing either")))
        result = self.pipeline().run("http://127.0.0.1:9/a")
        self.assertEqual(CALLS, [1, 2])
        self.assertEqual(result.status, "failed")
        tried = [item.level for item in result.attempts if item.status != "skipped"]
        self.assertEqual(tried, [1, 2])
        skipped = [item for item in result.attempts if item.status == "skipped"]
        self.assertTrue(skipped and skipped[0].reason,
                        "the log must state why browser capture was not tried")

    def test_attempt_log_explains_each_level(self) -> None:
        self.install(one=fails(NoMediaFoundError("no media signal")),
                     two=fails(NoMediaFoundError("no candidates")))
        result = self.pipeline().run("http://127.0.0.1:9/a")
        for attempt in result.attempts:
            self.assertTrue(attempt.reason, "every level must say why it gave up")
            if attempt.status == "failed":
                self.assertTrue(attempt.code, "a failed level needs a machine-readable code")

    def test_drm_is_a_hard_stop(self) -> None:
        self.install(one=fails(DrmProtectedError("widevine pssh")),
                     two=fails(NoMediaFoundError("should never run")))
        result = self.pipeline().run("http://127.0.0.1:9/drm")
        self.assertEqual(CALLS, [1], "a protection signal must not promote the next level")
        self.assertEqual(result.error["code"], "DRM_PROTECTED")
        self.assertEqual(result.attempts[0].status, "blocked")

    def test_paywall_is_a_hard_stop(self) -> None:
        self.install(one=fails(PaywallError("402")), two=fails(NoMediaFoundError("x")))
        result = self.pipeline().run("http://127.0.0.1:9/paid")
        self.assertEqual(CALLS, [1])
        self.assertEqual(result.error["code"], "AUTH_REQUIRED")

    def test_cancel_before_start(self) -> None:
        self.install(one=fails(NoMediaFoundError("x")))
        cancel = threading.Event()
        cancel.set()
        result = self.pipeline().run("http://127.0.0.1:9/a", cancel=cancel)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(CALLS, [])

    def test_error_is_reported_with_user_message(self) -> None:
        self.install(one=fails(NoMediaFoundError("nothing")), two=fails(NoMediaFoundError("n")))
        result = self.pipeline().run("http://127.0.0.1:9/a")
        self.assertIn("user_message", result.error)
        self.assertTrue(result.error["user_message"])


@unittest.skipUnless(HAS_FFMPEG, "ffmpeg/ffprobe not on PATH")
class TestDelivery(Base):
    def muxed(self, staging: Path) -> Path:
        path = staging / "clip.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10", "-f", "lavfi",
               "-i", "sine=frequency=440", "-t", "1", "-c:v", "libx264", "-preset",
               "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(path))
        return path

    def silent(self, staging: Path) -> Path:
        path = staging / "silent.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10", "-t", "1", "-c:v",
               "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path))
        return path

    def test_playable_file_is_delivered(self) -> None:
        self.install(one=delivers(self.muxed))
        result = self.pipeline().run("http://127.0.0.1:9/ok", only_level=1)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.level, 1)
        self.assertTrue(Path(result.path).exists())
        self.assertIn("out", str(result.path))
        self.assertTrue(result.probe.get("has_audio"), result.probe)

    def test_silent_file_is_blocked_by_default(self) -> None:
        self.install(one=delivers(self.silent))
        result = self.pipeline().run("http://127.0.0.1:9/silent", only_level=1)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error["code"], "SILENT_FILE_BLOCKED")
        delivered = list((self.root / "out").glob("*")) if (self.root / "out").exists() else []
        self.assertEqual(delivered, [], "a silent file must never reach the output folder")

    def test_silent_file_can_be_accepted_on_purpose(self) -> None:
        self.install(one=delivers(self.silent))
        result = self.pipeline(mux={"strict_av": False}).run(
            "http://127.0.0.1:9/silent", only_level=1)
        self.assertEqual(result.status, "ok")

    def test_video_only_expectation_is_not_treated_as_silent(self) -> None:
        self.install(one=delivers(self.silent, expects_audio=False))
        result = self.pipeline().run("http://127.0.0.1:9/videoonly", only_level=1)
        self.assertEqual(result.status, "ok")


if __name__ == "__main__":
    unittest.main()
