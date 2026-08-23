"""Level 1: yt-dlp wrapper. No extractor code lives here, by constraint.

Two details that matter more than they look:

* `--ignore-config` - a user's global yt-dlp.conf silently changing our output
  format is an unreproducible support nightmare. We opt out of it.
* Metadata probe before download - `--dump-single-json --no-download` lets us
  refuse DRM and paywalled media *before* a single media byte moves, which is
  both the legal boundary and a much better error message.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import queue
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .. import drm
from ..errors import (
    InsufficientStorageError, JobCancelled, NoMediaFoundError, VidpipeError,
    text_has_storage_failure,
)
from ..media import SubTrack
from ..ytdlp import YtdlpManager
from .base import LevelContext, LevelOutcome, safe_filename

PROGRESS_TOKEN = "VPPROG"
PROGRESS_TEMPLATE = (
    f"download:{PROGRESS_TOKEN}|%(progress.downloaded_bytes)s|%(progress.total_bytes)s"
    "|%(progress.total_bytes_estimate)s|%(progress.speed)s|%(progress.eta)s|%(progress.fragment_index)s"
)


def _child_env() -> Dict[str, str]:
    """Tell yt-dlp to write UTF-8, because we decode UTF-8.

    yt-dlp is a Python program. On Windows a child Python writes to a pipe in
    the console code page, which cannot represent a Cyrillic or emoji title.
    Forcing the child to emit UTF-8 and the parent to read UTF-8 is one
    matched pair: fixing only one half moves the crash instead of removing it.
    """
    return {**os.environ, "PYTHONIOENCODING": "utf-8"}


def _as_number(value: str) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _last_error_line(text: str) -> str:
    """Pull yt-dlp's own reason out of its output.

    Wrapping every failure in "yt-dlp could not download this URL" hid the one
    piece of information a user can act on: whether the host demanded a login,
    whether a media URL had expired, or whether the requested format is gone.
    An explicit ERROR line wins; otherwise fall back to a recognisable hint.
    """
    error = ""
    hint = ""
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        lowered = stripped.lower()
        if lowered.startswith("error"):
            error = stripped
        elif (
            "unable to" in lowered
            or "unsupported url" in lowered
            or "requested format" in lowered
            or "sign in" in lowered
            or "expired" in lowered
        ):
            hint = stripped
    return (error or hint)[:300]


# yt-dlp writes subtitles *before* it downloads the media, and a failure in
# that step aborts the whole run. These are the phrases it uses when the
# subtitle step - not the video - is what broke.
SUBTITLE_FAILURE_MARKERS = (
    "unable to download video subtitles",
    "unable to download subtitles",
    "unable to download automatic captions",
    "unable to write subtitles",
    "unable to extract subtitles",
    "unable to embed subtitles",
    "error downloading subtitles",
    "no subtitles for the requested languages",
    "requested subtitles",
    "embedsubtitle",
)

# yt-dlp goes quiet while ffmpeg merges a large file, so a silent pipe is not
# proof of a stall. Report the silence, never kill on it.
STALL_NOTICE_SECONDS = 90.0


def _is_subtitle_failure(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in SUBTITLE_FAILURE_MARKERS)


class Level1Ytdlp:
    level = 1

    def __init__(self, ctx: LevelContext, manager: YtdlpManager) -> None:
        self.ctx = ctx
        self.manager = manager

    # ---- argv construction (pure, unit-tested) ------------------------
    def format_selector(self) -> str:
        cfg = self.ctx.cfg
        if cfg.audio_only():
            return "ba/b"
        height = cfg.quality_height()
        if height:
            return (
                f"bv*[height<={height}]+ba/b[height<={height}]/"
                f"bv*[height<={height}]/bv*+ba/b"
            )
        return "bv*+ba/b"

    def build_args(self, url: str, out_dir: Path, temp_dir: Path, print_file: Path,
                   *, subtitles: bool = True) -> List[str]:
        cfg = self.ctx.cfg
        net = cfg.network
        args: List[str] = [
            "--ignore-config",
            "--no-colors",
            "--newline",
            "--no-playlist",
            "--continue",
            "--progress-template", PROGRESS_TEMPLATE,
            "--print-to-file", "after_move:filepath", str(print_file),
            "--paths", f"home:{out_dir}",
            "--paths", f"temp:{temp_dir}",
            "-o", cfg.filename_template,
            "-f", self.format_selector(),
            "--retries", str(net.retries),
            "--fragment-retries", str(net.retries),
            "--concurrent-fragments", str(max(1, min(net.workers, net.per_domain_workers))),
        ]
        # Own-side throttling: mirror our token bucket into yt-dlp's own knobs.
        if net.max_bytes_per_second > 0:
            args += ["--limit-rate", str(net.max_bytes_per_second)]
        if net.requests_per_second and net.requests_per_second < 4:
            args += ["--sleep-requests", f"{1.0 / net.requests_per_second:.2f}"]
        if not cfg.audio_only():
            args += ["--merge-output-format", cfg.mux.container]
        if cfg.subtitles.enabled and subtitles:
            args += ["--write-subs", "--sub-langs", ",".join(cfg.subtitles.languages)]
            if cfg.subtitles.auto_generated:
                args.append("--write-auto-subs")
            if cfg.subtitles.embed:
                args.append("--embed-subs")
        if cfg.subtitles.chapters:
            args.append("--embed-chapters")
        args += ["--embed-metadata", url]
        return args

    # ---- probe --------------------------------------------------------
    def probe(self, url: str) -> Dict[str, Any]:
        exe = self.manager.resolve()
        cmd = [
            str(exe), "--ignore-config", "--no-colors", "--no-warnings",
            "--dump-single-json", "--no-download", "--no-playlist", url,
        ]
        # --dump-single-json returns the title and description verbatim, and
        # those are routinely Cyrillic or emoji on any site.
        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=180, env=_child_env(),
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            verdict = drm.classify_ytdlp_stderr(proc.stderr)
            verdict.raise_if_blocked()
            reason = _last_error_line(proc.stderr)
            raise NoMediaFoundError(
                f"yt-dlp could not describe {url}: {(proc.stderr or '').strip()[:300]}",
                user_message=(
                    f"yt-dlp could not read this URL - {reason}"
                    if reason else "yt-dlp does not support this URL."
                ),
                remediation="Vidpipe will try Level 2 (generic parsing) next.",
            )
        try:
            info = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise NoMediaFoundError(f"yt-dlp returned invalid JSON: {exc}") from exc
        drm.classify_ytdlp_info(info).raise_if_blocked()
        return info

    # ---- run ----------------------------------------------------------
    def run(self, url: str, out_dir: Path) -> LevelOutcome:
        started = time.monotonic()
        ctx = self.ctx
        exe = self.manager.resolve()
        state = self.manager.state()
        ctx.events.publish(
            "level_start", job=ctx.job_id, level=1,
            detail=f"yt-dlp {state.version}",
        )
        info: Dict[str, Any] = {}
        # `not audio_only() or True` is always True - the audio_only half was
        # dead code. Keep the strict default, because the silent-file guarantee
        # depends on it, but state it honestly: the probe below is what knows.
        expects_audio = True
        subs_available = False
        chapters: List[Dict[str, Any]] = []
        title = ""
        if ctx.cfg.pipeline.level1_probe_first:
            info = self.probe(url)
            title = str(info.get("title") or "")
            formats = [f for f in (info.get("formats") or []) if isinstance(f, dict)]
            has_audio_format = any(
                (f.get("acodec") or "none") != "none" for f in formats
            ) or bool(info.get("acodec") and info.get("acodec") != "none")
            expects_audio = has_audio_format or not formats
            subs_available = bool(info.get("subtitles") or info.get("automatic_captions"))
            chapters = [
                {"start": c.get("start_time"), "end": c.get("end_time"), "title": c.get("title")}
                for c in (info.get("chapters") or [])
                if isinstance(c, dict)
            ]

        temp_dir = ctx.workdir / "ytdlp-temp"
        temp_dir.mkdir(parents=True, exist_ok=True)
        print_file = ctx.workdir / "final-path.txt"
        notes: List[str] = []
        want_subs = ctx.cfg.subtitles.enabled
        path: Optional[Path] = None
        # Two passes at most; the second drops the subtitle flags. yt-dlp
        # fetches subtitles *before* the media, so a single unavailable caption
        # track used to cost the user the whole video. Subtitles are the
        # optional part of this job and must never outrank the video.
        for attempt in range(2):
            if print_file.exists():
                print_file.unlink()
            args = self.build_args(url, out_dir, temp_dir, print_file,
                                   subtitles=want_subs)
            cmd = [str(exe), *args]
            ctx.telemetry.event("level1_start", url=url, ytdlp_version=state.version,
                                args=len(args), subtitles=want_subs)
            returncode, stderr_text = self._run_ytdlp(cmd)
            path = self._resolve_output(print_file, out_dir)
            if returncode == 0:
                break
            # `--print-to-file after_move:filepath` only fires once the file is
            # downloaded, merged and moved into place. If it named a real file,
            # whatever failed afterwards (subtitles, metadata, thumbnails) is
            # no reason to throw a finished download away.
            if path is not None:
                reason = _last_error_line(stderr_text)
                notes.append(
                    f"yt-dlp exited {returncode} after the file was complete"
                    + (f": {reason}" if reason else "")
                )
                ctx.telemetry.event("level1_kept_after_error",
                                    returncode=returncode, reason=reason)
                break
            if attempt == 0 and want_subs and _is_subtitle_failure(stderr_text):
                want_subs = False
                notes.append("subtitles were skipped: yt-dlp could not fetch them")
                ctx.telemetry.event("subtitles_skipped",
                                    reason=_last_error_line(stderr_text))
                ctx.events.publish(
                    "status", job=ctx.job_id,
                    message="Subtitles are unavailable - retrying with video only",
                )
                continue
            drm.classify_ytdlp_stderr(stderr_text).raise_if_blocked()
            if text_has_storage_failure(stderr_text):
                raise InsufficientStorageError(
                    f"yt-dlp exited {returncode}: {stderr_text[-400:]}"
                )
            reason = _last_error_line(stderr_text)
            raise NoMediaFoundError(
                f"yt-dlp exited {returncode}: {stderr_text[-400:]}",
                user_message=(
                    f"yt-dlp could not download this URL - {reason}"
                    if reason else "yt-dlp could not download this URL."
                ),
                remediation="Vidpipe will try the next level automatically.",
            )

        if path is None:
            raise NoMediaFoundError(
                "yt-dlp reported success but no output file was found",
                user_message="The download finished but no file was produced.",
            )
        subs = self._collect_sidecar_subs(path)
        return LevelOutcome(
            level=1,
            status="ok",
            path=path,
            title=title or safe_filename(path.stem),
            info={"id": info.get("id"), "extractor": info.get("extractor"),
                  "ytdlp_version": state.version, "duration": info.get("duration")},
            subs=subs,
            chapters=chapters,
            expects_audio=bool(expects_audio),
            subs_available=subs_available or bool(subs),
            already_muxed=True,
            notes=notes,
            seconds=round(time.monotonic() - started, 3),
        )

    def _stop(self, process: subprocess.Popen) -> None:
        """Terminate, then kill. A wedged yt-dlp must not outlive its job."""
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass

    def _run_ytdlp(self, cmd: List[str]) -> Tuple[int, str]:
        """One yt-dlp run -> (returncode, the last lines it printed).

        Both pipes are drained by threads for two separate reasons:

        * stderr, because reading it only after process.wait() deadlocks as
          soon as yt-dlp writes more than the OS pipe buffer (~64 KB) - it
          blocks on write while we block reading stdout, and wait() never
          returns. Fragment retries fill that buffer on long downloads.
        * stdout, because iterating it from this thread blocks inside a read
          syscall. The cancel check only ran when a line arrived, so a silent
          or stalled yt-dlp could not be aborted at all: the job sat in
          "downloading" forever and Cancel did nothing.
        """
        ctx = self.ctx
        process = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace", bufsize=1, env=_child_env(),
        )
        stderr_tail: List[str] = []
        stderr_lines: List[str] = []
        # Standard-library queue: absolute imports mean vidpipe/queue.py cannot
        # shadow it. Unbounded on purpose - a bounded queue would block the
        # reader thread once this loop stops consuming after a cancel.
        stdout_lines: "queue.Queue[Optional[str]]" = queue.Queue()

        def drain_stdout() -> None:
            stream = process.stdout
            try:
                if stream is not None:
                    for raw in stream:
                        stdout_lines.put(raw.rstrip())
            except (OSError, ValueError):
                pass
            finally:
                stdout_lines.put(None)

        def drain_stderr() -> None:
            stream = process.stderr
            if stream is None:
                return
            try:
                for raw in stream:
                    stderr_lines.append(raw.rstrip())
                    del stderr_lines[:-200]
            except (OSError, ValueError):
                pass

        readers = [
            threading.Thread(target=drain_stdout, name="ytdlp-stdout", daemon=True),
            threading.Thread(target=drain_stderr, name="ytdlp-stderr", daemon=True),
        ]
        for reader in readers:
            reader.start()

        last_output = time.monotonic()
        silent = False
        try:
            while True:
                if ctx.cancelled():
                    self._stop(process)
                    raise JobCancelled("cancelled during yt-dlp download")
                try:
                    line = stdout_lines.get(timeout=0.5)
                except queue.Empty:
                    idle = time.monotonic() - last_output
                    if idle >= STALL_NOTICE_SECONDS and not silent:
                        silent = True
                        ctx.events.publish(
                            "status", job=ctx.job_id,
                            message=(f"No output from yt-dlp for {int(idle)}s - "
                                     "still running; press Cancel to stop"),
                        )
                    continue
                if line is None:
                    break
                last_output = time.monotonic()
                silent = False
                if line.startswith(PROGRESS_TOKEN):
                    self._publish_progress(line)
                elif line:
                    stderr_tail.append(line)
        finally:
            try:
                process.wait(timeout=300)
            except subprocess.TimeoutExpired:
                self._stop(process)
            for reader in readers:
                reader.join(timeout=10)
            # Close both pipes explicitly. A job can now start two processes
            # and the local server is long-lived, so leaving the descriptors
            # to the garbage collector would leak them.
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            stderr_tail.extend(stderr_lines)
        code = process.returncode
        return (code if code is not None else -1), "\n".join(stderr_tail[-40:])

    def _publish_progress(self, line: str) -> None:
        parts = line.split("|")
        if len(parts) < 6:
            return
        downloaded = _as_number(parts[1])
        total = _as_number(parts[2]) or _as_number(parts[3])
        speed = _as_number(parts[4])
        eta = _as_number(parts[5])
        self.ctx.events.publish(
            "progress", job=self.ctx.job_id, level=1,
            bytes=downloaded, total=total, speed=speed, eta=eta,
            percent=round(downloaded / total * 100, 1) if downloaded and total else None,
        )

    def _resolve_output(self, print_file: Path, out_dir: Path) -> Optional[Path]:
        if print_file.is_file():
            for line in reversed(print_file.read_text(encoding="utf-8", errors="replace").splitlines()):
                candidate = Path(line.strip())
                if candidate.is_file():
                    return candidate
        media_exts = {".mkv", ".mp4", ".webm", ".m4a", ".mp3", ".opus", ".flac", ".mov"}
        candidates = [
            item for item in out_dir.glob("*")
            if item.is_file() and item.suffix.lower() in media_exts
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: item.stat().st_mtime)

    def _collect_sidecar_subs(self, media_path: Path) -> List[SubTrack]:
        tracks: List[SubTrack] = []
        stem = media_path.stem
        for item in media_path.parent.glob(f"{glob_escape(stem)}*"):
            if item.suffix.lower() not in {".vtt", ".srt", ".ass", ".ssa"}:
                continue
            tracks.append(SubTrack(path=item, language=sidecar_language(item.stem)))
        return tracks

    def repair_audio(self, url: str, out_dir: Path) -> Optional[Path]:
        """Fetch the best audio-only stream so the assembler can fix a silent file."""
        exe = self.manager.resolve()
        target = out_dir / "repair-audio.%(ext)s"
        cmd = [
            str(exe), "--ignore-config", "--no-colors", "--no-playlist",
            "-f", "ba", "-o", str(target), url,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=3600, env=_child_env(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        produced = sorted(out_dir.glob("repair-audio.*"), key=lambda item: item.stat().st_mtime)
        return produced[-1] if produced else None


_LANGUAGE_RE = re.compile(r"^[a-zA-Z]{2,3}([_-][a-zA-Z0-9]{2,8})?$")


def sidecar_language(stem: str) -> str:
    """`movie.en` -> "en"; `movie.1080p` -> "und", not "1080p".

    Sidecars are named `<title>.<lang>.<ext>`, but the title itself may
    contain dots ("My.Movie.2024.en.vtt"), and a short trailing fragment is
    not automatically a language. Any fragment up to eight characters used to
    be accepted, so the muxer wrote nonsense like `language=1080p` into the
    file and players ignored or rejected the track.
    """
    parts = stem.split(".")
    if len(parts) < 2:
        return "und"
    tail = parts[-1]
    return tail if _LANGUAGE_RE.match(tail) else "und"


def glob_escape(text: str) -> str:
    return text.replace("[", "[[]").replace("]", "[]]").replace("*", "[*]").replace("?", "[?]")
