"""Offline end-to-end self test.

Every claim in the design note about "silent files", "DRM aborts" and
"A/V mux" is only worth something if it is executable. This module builds real
HLS and progressive fixtures with ffmpeg, serves them from an in-process HTTP
server on 127.0.0.1 and drives the real Level 2 pipeline against them. No
network access and no third-party site is involved, so it can run in CI and on
a locked-down machine.

Run it with: `vidpipe selftest`
"""

from __future__ import annotations

import functools
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import Config
from .errors import ToolMissingError
from .events import EventBus
from .pipeline import JobResult, Pipeline
from .telemetry import Telemetry

VTT = """WEBVTT

00:00:00.000 --> 00:00:03.000
Vidpipe self test line one

00:00:03.000 --> 00:00:06.000
Vidpipe self test line two
"""

PAGE_HTML = """<!doctype html>
<html><head>
<title>Self test clip page</title>
<meta property="og:title" content="Self test clip">
</head><body>
<h1>Self test clip page</h1>
<video controls poster="poster.jpg">
  <source src="clip.mp4" type="video/mp4">
</video>
</body></html>
"""


def _ffmpeg() -> str:
    candidate = os.environ.get("VIDPIPE_FFMPEG") or shutil.which("ffmpeg")
    if not candidate:
        raise ToolMissingError("ffmpeg")
    return candidate


def _run(cmd: List[str]) -> None:
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"fixture command failed: {' '.join(cmd[:6])}...\n{proc.stderr[-800:]}")


# --------------------------------------------------------------------------
# fixtures
# --------------------------------------------------------------------------
def build_fixtures(root: Path) -> None:
    """Generate a small clear HLS stream with separate A/V plus edge cases."""
    ffmpeg = _ffmpeg()
    root.mkdir(parents=True, exist_ok=True)
    base = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]

    # Video-only rendition (this is what makes the silent-file failure real).
    _run(base + [
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15", "-t", "6",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-g", "15",
        "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(root / "v%d.ts"), str(root / "v.m3u8"),
    ])
    # Audio-only rendition, referenced through EXT-X-MEDIA.
    _run(base + [
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
        "-c:a", "aac", "-b:a", "96k",
        "-f", "hls", "-hls_time", "2", "-hls_playlist_type", "vod",
        "-hls_segment_filename", str(root / "a%d.ts"), str(root / "a.m3u8"),
    ])
    # Progressive muxed file for the Level 2 direct/HTML paths.
    _run(base + [
        "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15",
        "-f", "lavfi", "-i", "sine=frequency=330",
        "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest", "-movflags", "+faststart", str(root / "clip.mp4"),
    ])

    (root / "sub.vtt").write_text(VTT, encoding="utf-8")
    (root / "subs.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:6\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n#EXTINF:6.000,\nsub.vtt\n#EXT-X-ENDLIST\n",
        encoding="utf-8",
    )
    (root / "page.html").write_text(PAGE_HTML, encoding="utf-8")

    media_audio = ('#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",'
                   'LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,URI="a.m3u8"')
    media_subs = ('#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",'
                  'LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,FORCED=NO,URI="subs.m3u8"')
    stream_inf = ('#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=320x240,'
                  'CODECS="avc1.42c01e,mp4a.40.2",AUDIO="aud",SUBTITLES="subs"')
    (root / "master.m3u8").write_text(
        "\n".join(["#EXTM3U", "#EXT-X-VERSION:4", media_audio, media_subs,
                   stream_inf, "v.m3u8", ""]),
        encoding="utf-8",
    )
    # Same master, but the declared audio rendition is missing (404).
    (root / "master-broken-audio.m3u8").write_text(
        "\n".join(["#EXTM3U", "#EXT-X-VERSION:4",
                   media_audio.replace('URI="a.m3u8"', 'URI="a-missing.m3u8"'),
                   stream_inf.replace(',SUBTITLES="subs"', ""), "v.m3u8", ""]),
        encoding="utf-8",
    )

    video_playlist = (root / "v.m3u8").read_text(encoding="utf-8")
    marker = "#EXT-X-MEDIA-SEQUENCE:0"
    drm_key = ('#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://selftest-key-id",'
               'KEYFORMAT="com.apple.streamingkeydelivery",KEYFORMATVERSIONS="1"')
    aes_key = '#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x00000000000000000000000000000000'
    for name, key_line in (("drm.m3u8", drm_key), ("aes128.m3u8", aes_key)):
        text = video_playlist
        text = (text.replace(marker, marker + "\n" + key_line, 1)
                if marker in text else key_line + "\n" + text)
        (root / name).write_text(text, encoding="utf-8")
    (root / "key.bin").write_bytes(b"0123456789abcdef")


class FixtureServer:
    """In-process static server; no subprocess to leak."""

    def __init__(self, root: Path) -> None:
        self.root = root
        handler = functools.partial(_QuietHandler, directory=str(root))
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> "FixtureServer":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def url(self, name: str) -> str:
        return "http://127.0.0.1:" + str(self.port) + "/" + name


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return


# --------------------------------------------------------------------------
# checks
# --------------------------------------------------------------------------
def _config(out_dir: Path, keep: bool) -> Config:
    cfg = Config.from_dict({
        "output_dir": str(out_dir),
        "telemetry_enabled": False,
        "network": {"workers": 3, "requests_per_second": 200.0, "burst": 50,
                    "retries": 2, "backoff_base": 0.05, "backoff_max": 0.2,
                    "acknowledged_risk": True},
        "pipeline": {"order": [2], "keep_workdir": keep},
        "sniffer": {"enabled": False},
        "subtitles": {"languages": ["en"], "auto_generated": True},
        "mux": {"container": "mkv"},
    })
    cfg.clamp()
    return cfg


def _error_code(result: JobResult) -> str:
    return ((result.error or {}).get("code") or "").upper()


def run_selftest(keep: bool = False, only: Optional[str] = None) -> Dict[str, Any]:
    started = time.time()
    root = Path(tempfile.mkdtemp(prefix="vidpipe-selftest-"))
    fixtures = root / "www"
    out_dir = root / "out"
    checks: List[Dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    try:
        try:
            build_fixtures(fixtures)
            check("fixtures", True, "generated HLS (separate A/V + subs), progressive mp4, "
                                    "DRM and AES-128 playlists with ffmpeg")
        except Exception as exc:  # noqa: BLE001
            check("fixtures", False, str(exc)[:400])
            return _report(checks, started, root, keep)

        cfg = _config(out_dir, keep)
        pipeline = Pipeline(cfg, events=EventBus(), telemetry=Telemetry(None, enabled=False),
                            manager=None, work_root=root / "work")

        with FixtureServer(fixtures) as server:
            cases: List[Tuple[str, Callable[[], None]]] = [
                ("hls_separate_av_muxed", lambda: _case_hls_av(pipeline, server, check)),
                ("progressive_mp4", lambda: _case_progressive(pipeline, server, check)),
                ("html_page_signal", lambda: _case_html(pipeline, server, check)),
                ("drm_abort", lambda: _case_drm(pipeline, server, check)),
                ("aes128_refused", lambda: _case_aes(pipeline, server, check)),
                ("no_silent_file_delivered", lambda: _case_silent(pipeline, server, check)),
            ]
            for name, runner in cases:
                if only and only != name:
                    continue
                try:
                    runner()
                except Exception as exc:  # noqa: BLE001
                    check(name, False, f"raised {type(exc).__name__}: {exc}"[:400])
        return _report(checks, started, root, keep)
    finally:
        if not keep:
            shutil.rmtree(root, ignore_errors=True)


def _probe_of(result: JobResult) -> Dict[str, Any]:
    return result.probe or {}


def _case_hls_av(pipeline: Pipeline, server: FixtureServer, check: Callable) -> None:
    result = pipeline.run(server.url("master.m3u8"), only_level=2)
    probe = _probe_of(result)
    ok = (result.status == "ok" and bool(probe.get("has_video"))
          and bool(probe.get("has_audio")))
    detail = (f"status={result.status} video={probe.get('video_codec')} "
              f"audio={probe.get('audio_codec')} subs_embedded={result.subs_embedded} "
              f"path={Path(result.path).name if result.path else None}")
    if not ok:
        detail += f" error={result.error}"
    check("hls_separate_av_muxed", ok, detail)
    check("subtitles_embedded", bool(result.subs_embedded) or bool(result.sidecars),
          f"embedded={result.subs_embedded} sidecars={len(result.sidecars or [])}")


def _case_progressive(pipeline: Pipeline, server: FixtureServer, check: Callable) -> None:
    result = pipeline.run(server.url("clip.mp4"), only_level=2)
    probe = _probe_of(result)
    ok = result.status == "ok" and probe.get("has_audio") and probe.get("has_video")
    check("progressive_mp4", bool(ok),
          f"status={result.status} audio={probe.get('audio_codec')} error={result.error}")


def _case_html(pipeline: Pipeline, server: FixtureServer, check: Callable) -> None:
    result = pipeline.run(server.url("page.html"), only_level=2)
    signal = None
    for attempt in result.attempts:
        if attempt.level == 2:
            signal = attempt.reason
    ok = result.status == "ok" and _probe_of(result).get("has_audio")
    check("html_page_signal", bool(ok),
          f"status={result.status} title={result.title!r} signal={signal} error={result.error}")


def _case_drm(pipeline: Pipeline, server: FixtureServer, check: Callable) -> None:
    result = pipeline.run(server.url("drm.m3u8"), only_level=2)
    code = _error_code(result)
    ok = result.status != "ok" and code == "DRM_PROTECTED"
    check("drm_abort", ok,
          f"status={result.status} code={code} message={(result.error or {}).get('user_message')}")


def _case_aes(pipeline: Pipeline, server: FixtureServer, check: Callable) -> None:
    result = pipeline.run(server.url("aes128.m3u8"), only_level=2)
    code = _error_code(result)
    message = json.dumps(result.error or {})
    ok = result.status != "ok" and ("AES-128" in message or code == "MANIFEST_UNSUPPORTED")
    check("aes128_refused", ok, f"status={result.status} code={code} "
                                f"message={(result.error or {}).get('user_message')}")


def _case_silent(pipeline: Pipeline, server: FixtureServer, check: Callable) -> None:
    """The manifest declares audio but the audio playlist is missing.

    The only acceptable outcomes are a clear failure or a delivered file that
    actually has audio. Delivering a silent file is a bug, not a trade-off.
    """
    result = pipeline.run(server.url("master-broken-audio.m3u8"), only_level=2)
    probe = _probe_of(result)
    delivered_silent = result.status == "ok" and not probe.get("has_audio")
    check("no_silent_file_delivered", not delivered_silent,
          f"status={result.status} code={_error_code(result)} "
          f"has_audio={probe.get('has_audio')}")


def _report(checks: List[Dict[str, Any]], started: float, root: Path,
            keep: bool) -> Dict[str, Any]:
    passed = sum(1 for check in checks if check["ok"])
    return {
        "ok": passed == len(checks) and bool(checks),
        "passed": passed,
        "total": len(checks),
        "seconds": round(time.time() - started, 2),
        "checks": checks,
        "fixtures": str(root) if keep else None,
    }
