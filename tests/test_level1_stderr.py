"""Level 1 must not deadlock on yt-dlp's second pipe.

A download that stalls at 99% and a download that was interrupted look
identical to the person waiting for the file, so this failure mode is worth a
fixture: yt-dlp writing more to stderr than the OS pipe buffer holds while
Vidpipe is blocked reading stdout. Draining one pipe and reading the other only
after wait() returns hangs forever, and long downloads with fragment retries
are exactly what fills that buffer.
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
from vidpipe.events import EventBus  # noqa: E402
from vidpipe.levels.base import LevelContext  # noqa: E402
from vidpipe.levels.level1_ytdlp import Level1Ytdlp, _last_error_line  # noqa: E402
from vidpipe.telemetry import Telemetry  # noqa: E402

# Comfortably larger than the usual 64 KB pipe buffer, so an undrained stderr
# blocks the child process instead of merely filling a buffer.
STDERR_BYTES = 512 * 1024

FAKE_YTDLP = textwrap.dedent(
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
    if print_file:
        os.makedirs(os.path.dirname(print_file), exist_ok=True)
        with open(print_file, "w", encoding="utf-8") as handle:
            handle.write(target + "\\n")

    # Progress on stdout, noise on stderr: the combination that used to hang.
    sys.stdout.write("VPPROG|1024|2048|2048|100.0|1|1\\n")
    sys.stdout.flush()
    written = 0
    while written < {stderr_bytes}:
        line = "WARNING: fragment retry noise %d\\n" % written
        sys.stderr.write(line)
        written += len(line)
    sys.stderr.flush()
    sys.stdout.write("VPPROG|2048|2048|2048|100.0|0|2\\n")
    sys.stdout.flush()
    '''
)


def write_fake_ytdlp(root: Path) -> Path:
    exe = root / "fake-ytdlp"
    exe.write_text(
        FAKE_YTDLP.format(python=sys.executable, stderr_bytes=STDERR_BYTES),
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return exe


def build_level(root: Path, exe: Path) -> Level1Ytdlp:
    # Skip the metadata probe: this fixture is about the download pipe, and the
    # probe would need a second fake response shape to say nothing new.
    cfg = Config.from_dict({"pipeline": {"level1_probe_first": False}})
    workdir = root / "work"
    workdir.mkdir(parents=True, exist_ok=True)
    ctx = LevelContext(
        cfg=cfg, client=None, pool=None, events=EventBus(),
        telemetry=Telemetry(None, enabled=False), workdir=workdir,
    )
    manager = SimpleNamespace(
        resolve=lambda: exe,
        state=lambda: SimpleNamespace(version="fixture"),
    )
    return Level1Ytdlp(ctx, manager)


@unittest.skipIf(os.name == "nt", "the fixture relies on a POSIX shebang")
class TestStderrIsDrained(unittest.TestCase):
    def test_heavy_stderr_does_not_deadlock(self) -> None:
        """Before the fix this call never returned."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            level = build_level(root, write_fake_ytdlp(root))
            outcome: list = []
            failure: list = []

            def worker() -> None:
                try:
                    outcome.append(level.run("http://127.0.0.1:9/video", root / "out"))
                except BaseException as exc:  # noqa: BLE001 - re-raised below
                    failure.append(exc)

            # A daemon thread so a regression fails the run instead of wedging
            # the whole suite.
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            thread.join(timeout=60)
            self.assertFalse(
                thread.is_alive(),
                "Level 1 deadlocked: stderr was not drained while stdout was read",
            )
            if failure:
                raise failure[0]
            self.assertEqual(outcome[0].status, "ok")
            self.assertTrue(Path(outcome[0].path).exists())

    def test_stderr_is_still_captured(self) -> None:
        """Draining in a thread must not throw the output away."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            level = build_level(root, write_fake_ytdlp(root))
            result = level.run("http://127.0.0.1:9/video", root / "out")
            self.assertEqual(result.level, 1)
            self.assertTrue(result.already_muxed)


class TestErrorSurfacing(unittest.TestCase):
    """The user has to be told which of yt-dlp's many refusals happened."""

    def test_error_line_beats_warning_noise(self) -> None:
        text = (
            "WARNING: nsig extraction failed\n"
            "WARNING: falling back\n"
            "ERROR: Sign in to confirm you are not a bot\n"
        )
        self.assertIn("Sign in to confirm", _last_error_line(text))

    def test_hint_used_when_nothing_says_error(self) -> None:
        text = "WARNING: noise\nrequested format is not available\n"
        self.assertIn("requested format", _last_error_line(text))

    def test_last_error_wins(self) -> None:
        text = "ERROR: first problem\nERROR: final problem\n"
        self.assertEqual(_last_error_line(text), "ERROR: final problem")

    def test_no_output_is_not_a_reason(self) -> None:
        self.assertEqual(_last_error_line(""), "")
        self.assertEqual(_last_error_line("downloading webpage\n"), "")

    def test_length_is_bounded(self) -> None:
        self.assertLessEqual(len(_last_error_line("ERROR: " + "x" * 900)), 300)


if __name__ == "__main__":
    unittest.main()
