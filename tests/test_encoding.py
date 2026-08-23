"""Child-process output is UTF-8, and the console code page must not decide.

The reported failure was `UnicodeDecodeError: 'charmap' codec can't decode
byte 0x98 in position 6580` at the *end* of a successful YouTube download.
That is not a download bug. `subprocess.run(..., text=True)` without an
explicit encoding decodes the pipe with `locale.getpreferredencoding()`, which
on a Russian Windows is cp1251 - and 0x98 is undefined there. ffprobe reports
the file's embedded metadata, so the video title travelled through that pipe.

Every test below fails on 0.12.5.
"""

import ast
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import vidpipe
from vidpipe.config import Config
from vidpipe.errors import MuxError
from vidpipe.events import EventBus
from vidpipe.levels.base import LevelContext
from vidpipe.levels.level1_ytdlp import Level1Ytdlp, _child_env
from vidpipe.media import probe, run_ffmpeg
from vidpipe.telemetry import Telemetry
from vidpipe.ytdlp import YtdlpManager

REPO = Path(__file__).resolve().parents[1]

# A title that is Cyrillic, then a byte that is not valid UTF-8 at all, then an
# emoji - whose UTF-8 encoding contains 0x98, the byte from the report.
FFPROBE_JSON = (
    b'{"format": {"tags": {"title": "'
    b'\xd0\x9a\xd0\xbb\xd0\xb8\xd0\xbf \x98 \xf0\x9f\x98\x80'
    b'"}}, "streams": [], "chapters": []}'
)

FAKE_FFPROBE = (
    "#!__PYTHON__\n"
    "import sys\n"
    "sys.stdout.buffer.write(__PAYLOAD__)\n"
)

FAKE_FFMPEG = (
    "#!__PYTHON__\n"
    "import sys\n"
    "sys.stderr.buffer.write(b'Stream title: \\x98 could not be written\\n')\n"
    "sys.exit(1)\n"
)


def write_fake(root: Path, name: str, template: str) -> Path:
    """A stand-in tool. Placeholders, not str.format: the payload has braces."""
    exe = root / name
    body = template.replace("__PYTHON__", sys.executable)
    body = body.replace("__PAYLOAD__", repr(FFPROBE_JSON))
    exe.write_text(body, encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return exe


class SubprocessContractTests(unittest.TestCase):
    """A rule, not a whack-a-mole list: every text pipe names its encoding."""

    def test_every_text_mode_subprocess_names_its_encoding(self) -> None:
        package = Path(vidpipe.__file__).resolve().parent
        offenders = []
        for path in sorted(package.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                text_mode = any(
                    kw.arg in ("text", "universal_newlines")
                    and isinstance(kw.value, ast.Constant)
                    and kw.value.value is True
                    for kw in node.keywords
                )
                named = {kw.arg for kw in node.keywords}
                if text_mode and "encoding" not in named:
                    offenders.append(f"{path.name}:{node.lineno}")
        self.assertEqual(offenders, [])

    def test_the_launcher_switches_the_console_to_utf8(self) -> None:
        bat = (REPO / "vidpipe.bat").read_text(encoding="utf-8")
        self.assertIn("chcp 65001", bat)
        self.assertIn("PYTHONUTF8", bat)
        self.assertIn("PYTHONIOENCODING", bat)


class ProbeEncodingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_probe_survives_a_byte_that_is_not_utf8(self) -> None:
        exe = write_fake(self.root, "fake-ffprobe", FAKE_FFPROBE)
        target = self.root / "clip.mkv"
        target.write_bytes(b"\x00")
        result = probe(target, ffprobe=str(exe))
        title = result.raw["format"]["tags"]["title"]
        self.assertTrue(title.startswith("\u041a\u043b\u0438\u043f"))
        # The emoji arrived intact; only the impossible byte was replaced.
        self.assertIn("\U0001f600", title)
        self.assertIn("\ufffd", title)

    def test_probe_asks_for_utf8(self) -> None:
        done = subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        with patch("vidpipe.media.subprocess.run", return_value=done) as run:
            probe(self.root / "clip.mkv", ffprobe="ffprobe")
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(run.call_args.kwargs["errors"], "replace")

    def test_ffmpeg_failure_is_a_mux_error_not_a_decode_error(self) -> None:
        exe = write_fake(self.root, "fake-ffmpeg", FAKE_FFMPEG)
        with self.assertRaises(MuxError):
            run_ffmpeg(["-i", "clip.mkv"], ffmpeg=str(exe))


class ChildEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_child_env_forces_utf8_and_keeps_the_rest(self) -> None:
        env = _child_env()
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
        for key in os.environ:
            self.assertIn(key, env)

    def level(self) -> Level1Ytdlp:
        workdir = self.root / "work"
        workdir.mkdir(parents=True, exist_ok=True)
        ctx = LevelContext(
            cfg=Config(), client=None, pool=None, events=EventBus(),
            telemetry=Telemetry(None, enabled=False), workdir=workdir, cancel=None,
        )
        manager = SimpleNamespace(
            resolve=lambda: self.root / "yt-dlp",
            state=lambda: SimpleNamespace(version="fixture"),
        )
        return Level1Ytdlp(ctx, manager)

    def test_the_metadata_probe_reads_and_writes_utf8(self) -> None:
        payload = '{"title": "\u041a\u043b\u0438\u043f", "formats": []}'
        done = subprocess.CompletedProcess([], 0, stdout=payload, stderr="")
        with patch("vidpipe.levels.level1_ytdlp.subprocess.run",
                   return_value=done) as run:
            try:
                self.level().probe("http://127.0.0.1:9/video")
            except Exception:
                # Whatever the minimal payload does downstream, the call has
                # already happened and its arguments are what this asserts.
                pass
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")
        self.assertEqual(run.call_args.kwargs["errors"], "replace")
        self.assertEqual(
            run.call_args.kwargs["env"]["PYTHONIOENCODING"], "utf-8"
        )

    def test_the_version_check_reads_utf8(self) -> None:
        seen = {}

        def runner(args, **kwargs):
            seen.update(kwargs)
            return subprocess.CompletedProcess(args, 0, stdout="2026.08.19\n",
                                               stderr="")

        manager = YtdlpManager(Config().update, self.root, runner=runner)
        self.assertEqual(manager.version_of(self.root / "yt-dlp"), "2026.08.19")
        self.assertEqual(seen["encoding"], "utf-8")


class PrintingTests(unittest.TestCase):
    def test_reconfiguring_a_replaced_stream_is_not_an_error(self) -> None:
        import io

        from vidpipe.cli import _never_crash_on_printing

        original = sys.stdout
        sys.stdout = io.StringIO()
        try:
            _never_crash_on_printing()  # must not raise on a StringIO
        finally:
            sys.stdout = original


if __name__ == "__main__":
    unittest.main()
