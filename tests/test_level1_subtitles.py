"""Subtitles are optional; the video is not.

yt-dlp fetches subtitles before it downloads the media, and a failure there is
fatal to the whole run, so one unavailable caption track used to cost the user
the entire film. These fixtures pin the priority: the video arrives even when
subtitles cannot, a finished file survives a later failure, and a silent yt-dlp
can still be cancelled instead of downloading forever.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import Config  # noqa: E402
from vidpipe.errors import JobCancelled  # noqa: E402
from vidpipe.events import EventBus  # noqa: E402
from vidpipe.levels.base import LevelContext  # noqa: E402
from vidpipe.levels.level1_ytdlp import Level1Ytdlp, _is_subtitle_failure  # noqa: E402
from vidpipe.telemetry import Telemetry  # noqa: E402

SUBS_FATAL = textwrap.dedent(
    '''\
    #!{python}
    import os, sys
    argv = sys.argv[1:]
    print_file = None
    out_dir = None
    for index, item in enumerate(argv):
        if item == "--print-to-file":
            print_file = argv[index + 2]
        if item == "--paths" and argv[index + 1].startswith("home:"):
            out_dir = argv[index + 1].split("home:", 1)[1]

    if "--write-subs" in argv:
        # How yt-dlp fails when the caption endpoint rate-limits it: before a
        # single byte of video has been fetched.
        sys.stderr.write("WARNING: nsig extraction failed\\n")
        sys.stderr.write(
            "ERROR: Unable to download video subtitles for 'ru': "
            "HTTP Error 429: Too Many Requests\\n"
        )
        sys.stderr.flush()
        sys.exit(1)

    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, "fixture.mkv")
    with open(target, "wb") as handle:
        handle.write(b"\\0" * 2048)
    with open(print_file, "w", encoding="utf-8") as handle:
        handle.write(target + "\\n")
    sys.stdout.write("VPPROG|2048|2048|2048|100.0|0|1\\n")
    sys.stdout.flush()
    '''
)

FAILS_AFTER_MOVE = textwrap.dedent(
    '''\
    #!{python}
    import os, sys
    argv = sys.argv[1:]
    print_file = None
    out_dir = None
    for index, item in enumerate(argv):
        if item == "--print-to-file":
            print_file = argv[index + 2]
        if item == "--paths" and argv[index + 1].startswith("home:"):
            out_dir = argv[index + 1].split("home:", 1)[1]

    os.makedirs(out_dir, exist_ok=True)
    target = os.path.join(out_dir, "fixture.mkv")
    with open(target, "wb") as handle:
        handle.write(b"\\0" * 2048)
    with open(print_file, "w", encoding="utf-8") as handle:
        handle.write(target + "\\n")
    sys.stdout.write("VPPROG|2048|2048|2048|100.0|0|1\\n")
    sys.stdout.flush()
    # The file is complete and moved into place; only the postprocessor broke.
    sys.stderr.write("ERROR: Postprocessing: Unable to embed subtitles\\n")
    sys.stderr.flush()
    sys.exit(1)
    '''
)

NEVER_SPEAKS = textwrap.dedent(
    '''\
    #!{python}
    import time
    # No stdout, no stderr, no exit: the shape of a stalled download.
    time.sleep(600)
    '''
)


def write_fake(root: Path, name: str, template: str) -> Path:
    exe = root / name
    exe.write_text(template.format(python=sys.executable), encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return exe


def build_level(root: Path, exe: Path, cancel=None) -> Level1Ytdlp:
    cfg = Config.from_dict({"pipeline": {"level1_probe_first": False}})
    workdir = root / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    ctx = LevelContext(
        cfg=cfg, client=None, pool=None, events=EventBus(),
        telemetry=Telemetry(None, enabled=False), workdir=workdir, cancel=cancel,
    )
    manager = SimpleNamespace(
        resolve=lambda: exe,
        state=lambda: SimpleNamespace(version="fixture"),
    )
    return Level1Ytdlp(ctx, manager)


def run_bounded(level: Level1Ytdlp, out_dir: Path, timeout: float = 60.0):
    """Run Level 1 off the main thread so a hang fails instead of wedging."""
    done: list = []
    failed: list = []

    def worker() -> None:
        try:
            done.append(level.run("http://127.0.0.1:9/video", out_dir))
        except BaseException as exc:  # noqa: BLE001 - inspected by the caller
            failed.append(exc)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout)
    return thread, done, failed


@unittest.skipIf(os.name == "nt", "the fixtures rely on a POSIX shebang")
class TestVideoOutranksSubtitles(unittest.TestCase):
    def test_unfetchable_subtitles_do_not_lose_the_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            level = build_level(root, write_fake(root, "fake-subs", SUBS_FATAL))
            thread, done, failed = run_bounded(level, root / "out")
            self.assertFalse(thread.is_alive(), "Level 1 never returned")
            if failed:
                raise AssertionError(
                    f"the video was lost to a subtitle failure: {failed[0]!r}"
                )
            outcome = done[0]
            self.assertEqual(outcome.status, "ok")
            self.assertTrue(Path(outcome.path).exists())
            self.assertTrue(
                any("subtitles were skipped" in note for note in outcome.notes),
                f"the skip was not reported to the user: {outcome.notes}",
            )

    def test_retry_drops_only_the_subtitle_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            level = build_level(root, write_fake(root, "fake-subs", SUBS_FATAL))
            args = level.build_args(
                "http://127.0.0.1:9/video", root / "out", root / "tmp",
                root / "print.txt", subtitles=False,
            )
            for flag in ("--write-subs", "--sub-langs", "--write-auto-subs",
                         "--embed-subs"):
                self.assertNotIn(flag, args)
            self.assertIn("--embed-chapters", args)
            self.assertEqual(args[-1], "http://127.0.0.1:9/video")

    def test_finished_file_survives_a_later_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            level = build_level(root, write_fake(root, "fake-late", FAILS_AFTER_MOVE))
            thread, done, failed = run_bounded(level, root / "out")
            self.assertFalse(thread.is_alive(), "Level 1 never returned")
            if failed:
                raise AssertionError(f"a complete file was discarded: {failed[0]!r}")
            outcome = done[0]
            self.assertTrue(Path(outcome.path).exists())
            self.assertTrue(
                any("after the file was complete" in note for note in outcome.notes),
                f"the late failure was not reported: {outcome.notes}",
            )

    def test_silent_ytdlp_can_still_be_cancelled(self) -> None:
        """The cancel check used to run only when a line of output arrived."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cancel = threading.Event()
            level = build_level(
                root, write_fake(root, "fake-quiet", NEVER_SPEAKS), cancel=cancel
            )
            threading.Timer(0.7, cancel.set).start()
            thread, done, failed = run_bounded(level, root / "out", timeout=30.0)
            self.assertFalse(
                thread.is_alive(),
                "a silent yt-dlp could not be cancelled: the job ran forever",
            )
            self.assertTrue(failed, "cancelling a silent download raised nothing")
            self.assertIsInstance(failed[0], JobCancelled)


class TestSubtitleFailureDetection(unittest.TestCase):
    def test_rate_limited_captions_are_a_subtitle_failure(self) -> None:
        self.assertTrue(_is_subtitle_failure(
            "ERROR: Unable to download video subtitles for 'ru': HTTP Error 429"
        ))

    def test_embed_step_is_a_subtitle_failure(self) -> None:
        self.assertTrue(_is_subtitle_failure(
            "ERROR: Postprocessing: Unable to embed subtitles"
        ))

    def test_a_real_video_failure_is_not_blamed_on_subtitles(self) -> None:
        self.assertFalse(_is_subtitle_failure(
            "ERROR: Sign in to confirm you are not a bot"
        ))
        self.assertFalse(_is_subtitle_failure(
            "ERROR: Requested format is not available"
        ))
        self.assertFalse(_is_subtitle_failure(""))


if __name__ == "__main__":
    unittest.main()
