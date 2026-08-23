"""The media assembly service: probe, decide, mux, verify.

Every level funnels through here, which is the point. The silent-file failure
exists because "download" and "assemble" are usually two teams' problems; in
Vidpipe one module owns "is the delivered file actually playable with audio".

Default container is Matroska so the normal path is a stream copy. MP4 is
supported and then codec compatibility is enforced explicitly.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .config import MuxConfig
from .errors import (
    InsufficientStorageError, MuxError, SilentFileError, ToolMissingError,
    is_storage_os_error, text_has_storage_failure,
)

MP4_AUDIO_COPY = {"aac", "mp3", "ac3", "eac3", "alac", "mp2"}
MP4_VIDEO_COPY = {"h264", "hevc", "av1", "mpeg4", "vp9"}
MKV_TEXT_COPY = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "vtt"}
TEXT_TO_MOV_TEXT = {"subrip", "srt", "webvtt", "vtt"}

INSTALL_HINT = (
    "Install ffmpeg and put it on PATH. Windows: `winget install Gyan.FFmpeg` "
    "or drop ffmpeg.exe/ffprobe.exe next to the Vidpipe executable in .\\bin\\."
)


def find_tool(name: str, override: Optional[str] = None) -> str:
    """Resolve ffmpeg/ffprobe: explicit override, env, bundled ./bin, then PATH."""
    exe = name + (".exe" if os.name == "nt" else "")
    candidates: List[str] = []
    if override:
        candidates.append(override)
    env = os.environ.get(f"VIDPIPE_{name.upper()}")
    if env:
        candidates.append(env)
    here = Path(__file__).resolve().parent
    candidates.extend([str(here.parent / "bin" / exe), str(here / "bin" / exe)])
    candidates.append(name)
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file() and os.access(str(path), os.X_OK):
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
    raise ToolMissingError(
        f"{name} not found",
        user_message=f"{name} is required to combine video and audio.",
        remediation=INSTALL_HINT,
    )


@dataclass
class Probe:
    path: Path
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def streams(self) -> List[Dict[str, Any]]:
        return [s for s in self.raw.get("streams", []) if isinstance(s, dict)]

    def by_type(self, codec_type: str) -> List[Dict[str, Any]]:
        return [s for s in self.streams if s.get("codec_type") == codec_type]

    @property
    def has_video(self) -> bool:
        return bool(self.by_type("video"))

    @property
    def has_audio(self) -> bool:
        return bool(self.by_type("audio"))

    @property
    def subtitle_count(self) -> int:
        return len(self.by_type("subtitle"))

    @property
    def video_codec(self) -> str:
        streams = self.by_type("video")
        return (streams[0].get("codec_name") or "").lower() if streams else ""

    @property
    def audio_codec(self) -> str:
        streams = self.by_type("audio")
        return (streams[0].get("codec_name") or "").lower() if streams else ""

    @property
    def height(self) -> int:
        streams = self.by_type("video")
        return int(streams[0].get("height") or 0) if streams else 0

    @property
    def duration(self) -> float:
        try:
            return float(self.raw.get("format", {}).get("duration") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @property
    def chapter_count(self) -> int:
        return len(self.raw.get("chapters") or [])

    def summary(self) -> Dict[str, Any]:
        return {
            "path": str(self.path),
            "has_video": bool(self.video_codec),
            "has_audio": bool(self.has_audio),
            "video_codec": self.video_codec or None,
            "audio_codec": self.audio_codec or None,
            "height": self.height or None,
            "duration": round(self.duration, 2) or None,
            "subtitles": self.subtitle_count,
            "chapters": self.chapter_count,
            "size": self.path.stat().st_size if self.path.exists() else 0,
        }


def probe(path: Path, ffprobe: Optional[str] = None) -> Probe:
    tool = ffprobe or find_tool("ffprobe")
    cmd = [
        tool, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", "-show_chapters", str(path),
    ]
    # ffprobe prints the file's own metadata tags, so this JSON contains the
    # video title verbatim - and yt-dlp was asked to embed it. Without an
    # explicit encoding Python decodes the pipe with the console code page:
    # on a Russian Windows that is cp1251, where byte 0x98 is undefined, so a
    # UTF-8 title killed the probe *after* the whole download had succeeded.
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    if proc.returncode != 0:
        raise MuxError(
            f"ffprobe failed on {path}: {proc.stderr.strip()[:400]}",
            user_message="The downloaded file could not be inspected.",
        )
    try:
        return Probe(path=Path(path), raw=json.loads(proc.stdout or "{}"))
    except json.JSONDecodeError as exc:
        raise MuxError(f"ffprobe returned invalid JSON: {exc}") from exc


@dataclass
class SubTrack:
    path: Path
    language: str = "und"
    name: str = ""
    codec: str = ""
    forced: bool = False

    def guessed_codec(self) -> str:
        if self.codec:
            return self.codec.lower()
        suffix = self.path.suffix.lower().lstrip(".")
        return {"srt": "subrip", "vtt": "webvtt", "ass": "ass", "ssa": "ssa"}.get(suffix, suffix)


@dataclass
class MuxPlan:
    container: str
    video_action: str = "copy"       # copy | none
    audio_action: str = "copy"       # copy | reencode | none
    subtitle_mode: str = "copy"      # copy | mov_text | sidecar
    reasons: List[str] = field(default_factory=list)
    expects_audio: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "container": self.container,
            "video": self.video_action,
            "audio": self.audio_action,
            "subtitles": self.subtitle_mode,
            "reasons": self.reasons,
        }


def decide_mux_plan(
    video: Optional[Probe],
    audio: Optional[Probe],
    subs: Sequence[SubTrack],
    cfg: MuxConfig,
    pin_container: bool = False,
) -> MuxPlan:
    """Pure decision function: copy whenever legal, transcode only when forced.

    Container switching is preferred over re-encoding: switching mkv<-mp4 is
    free and lossless, re-encoding costs CPU and quality.
    """
    container = cfg.container
    reasons: List[str] = []
    video_codec = video.video_codec if video else ""
    audio_codec = ""
    if audio is not None:
        audio_codec = audio.audio_codec
    elif video is not None and video.has_audio:
        audio_codec = video.audio_codec

    if container == "mp4":
        if video_codec and video_codec not in MP4_VIDEO_COPY:
            if pin_container:
                reasons.append(f"video codec {video_codec} is not MP4-safe; container kept by request")
            else:
                container = "mkv"
                reasons.append(f"switched to mkv: video codec {video_codec} is not MP4-safe (lossless switch beats re-encode)")
        if container == "mp4" and audio_codec and audio_codec not in MP4_AUDIO_COPY:
            if pin_container:
                if cfg.allow_reencode:
                    reasons.append(f"re-encoding {audio_codec} to {cfg.audio_fallback_codec} for MP4")
                else:
                    reasons.append(f"audio codec {audio_codec} is not MP4-safe and re-encode is disabled")
            else:
                container = "mkv"
                reasons.append(f"switched to mkv: audio codec {audio_codec} is not MP4-safe")

    audio_action = "none"
    if audio_codec:
        audio_action = "copy"
        if container == "mp4" and audio_codec not in MP4_AUDIO_COPY and cfg.allow_reencode:
            audio_action = "reencode"
    if cfg.loudnorm and audio_action != "none":
        audio_action = "reencode"
        reasons.append("loudnorm requested, so audio is re-encoded")

    subtitle_mode = "copy"
    if subs:
        codecs = {track.guessed_codec() for track in subs}
        if container == "mp4":
            if codecs <= TEXT_TO_MOV_TEXT:
                subtitle_mode = "mov_text"
                reasons.append("subtitles converted to mov_text for MP4")
            else:
                subtitle_mode = "sidecar"
                reasons.append(f"subtitle codecs {sorted(codecs)} cannot be embedded in MP4; kept as sidecar files")
        elif not codecs <= MKV_TEXT_COPY:
            subtitle_mode = "sidecar"
            reasons.append(f"subtitle codecs {sorted(codecs)} unsupported for embedding; kept as sidecar files")

    return MuxPlan(
        container=container,
        video_action="copy" if video_codec else "none",
        audio_action=audio_action,
        subtitle_mode=subtitle_mode,
        reasons=reasons,
        expects_audio=bool(audio_codec),
    )


def write_chapters_metadata(chapters: Sequence[Dict[str, Any]], path: Path) -> Optional[Path]:
    """Write an ffmetadata file. Chapters are `{start, end, title}` in seconds."""
    usable = [c for c in chapters if c.get("end") is not None and c.get("start") is not None]
    if not usable:
        return None
    lines = [";FFMETADATA1"]
    for chapter in usable:
        start = int(round(float(chapter["start"]) * 1000))
        end = int(round(float(chapter["end"]) * 1000))
        if end <= start:
            continue
        title = str(chapter.get("title") or "").replace("\n", " ")
        for char in ("=", ";", "#", "\\"):
            title = title.replace(char, "\\" + char)
        lines += ["", "[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={end}", f"title={title}"]
    if len(lines) == 1:
        return None
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def build_ffmpeg_args(
    plan: MuxPlan,
    *,
    video: Optional[Path],
    audio: Optional[Path],
    subs: Sequence[SubTrack] = (),
    chapters_file: Optional[Path] = None,
    out: Path,
    cfg: MuxConfig,
) -> List[str]:
    """Assemble the argv (without the ffmpeg binary itself) - pure and testable."""
    args: List[str] = ["-hide_banner", "-loglevel", "error", "-y"]
    inputs: List[Path] = []
    if video is not None:
        inputs.append(video)
    if audio is not None and audio != video:
        inputs.append(audio)
    embed_subs = list(subs) if plan.subtitle_mode in ("copy", "mov_text") else []
    sub_start = len(inputs)
    inputs.extend(track.path for track in embed_subs)
    meta_index = None
    if chapters_file is not None:
        meta_index = len(inputs)
        inputs.append(chapters_file)
    for item in inputs:
        args += ["-i", str(item)]

    if video is not None:
        args += ["-map", "0:v:0"]
    if audio is not None and audio != video:
        args += ["-map", "1:a:0"]
    elif video is not None and plan.expects_audio:
        args += ["-map", "0:a:0"]
    for offset, _track in enumerate(embed_subs):
        args += ["-map", f"{sub_start + offset}:s:0"]

    args += ["-c:v", "copy"] if video is not None else []
    if plan.audio_action == "copy":
        args += ["-c:a", "copy"]
    elif plan.audio_action == "reencode":
        args += ["-c:a", cfg.audio_fallback_codec, "-b:a", cfg.audio_fallback_bitrate]
        if cfg.loudnorm:
            args += ["-af", "loudnorm=I=-16:TP=-1.5:LRA=11"]
    if embed_subs:
        args += ["-c:s", "mov_text" if plan.subtitle_mode == "mov_text" else "copy"]
        for offset, track in enumerate(embed_subs):
            args += [f"-metadata:s:s:{offset}", f"language={track.language or 'und'}"]
            if track.name:
                args += [f"-metadata:s:s:{offset}", f"title={track.name}"]
            if track.forced:
                args += [f"-disposition:s:{offset}", "forced"]
    if meta_index is not None:
        args += ["-map_metadata", str(meta_index)]
    if plan.container == "mp4" and cfg.faststart:
        args += ["-movflags", "+faststart"]
    args += ["-f", "matroska" if plan.container == "mkv" else "mp4", str(out)]
    return args


def run_ffmpeg(args: Sequence[str], ffmpeg: Optional[str] = None, timeout: Optional[float] = None) -> str:
    tool = ffmpeg or find_tool("ffmpeg")
    # Same reason as probe(): ffmpeg echoes stream titles and input paths back
    # on stderr, and that text is UTF-8 no matter what the console code page is.
    try:
        proc = subprocess.run(
            [tool, *args], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        # subprocess.run has already killed the child by this point. A hung mux
        # must fail the job with a readable error, not hold it forever.
        raise MuxError(
            f"ffmpeg timed out after {exc.timeout:.0f}s",
            user_message="Merging the file took too long and was stopped.",
        ) from exc
    if proc.returncode != 0:
        if text_has_storage_failure(proc.stderr or ""):
            raise InsufficientStorageError(
                f"ffmpeg exited {proc.returncode}: {proc.stderr.strip()[:600]}"
            )
        raise MuxError(
            f"ffmpeg exited {proc.returncode}: {proc.stderr.strip()[:600]}",
            evidence={"args": list(args)[:40]},
        )
    return proc.stderr


def concat_segments(segments: Sequence[Path], out: Path, chunk: int = 1024 * 1024) -> Path:
    """Byte-concatenate MPEG-TS / fMP4 segments (init segment first)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with out.open("wb") as sink:
            for segment in segments:
                with Path(segment).open("rb") as source:
                    shutil.copyfileobj(source, sink, chunk)
    except OSError as exc:
        if is_storage_os_error(exc):
            raise InsufficientStorageError(
                f"{type(exc).__name__} while concatenating {out}: {exc}",
                evidence={"errno": exc.errno},
            ) from exc
        raise
    return out


def remux(source: Path, out: Path, container: str = "mkv", ffmpeg: Optional[str] = None) -> Path:
    run_ffmpeg(
        [
            "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
            "-c", "copy", "-f", "matroska" if container == "mkv" else "mp4", str(out),
        ],
        ffmpeg=ffmpeg,
    )
    return out


def verify_output(
    path: Path,
    *,
    expect_audio: bool,
    expect_video: bool = True,
    strict: bool = True,
    ffprobe: Optional[str] = None,
) -> Probe:
    """The silent-file gate. Nothing reaches the user without passing here."""
    result = probe(path, ffprobe=ffprobe)
    if expect_video and not result.has_video:
        raise MuxError(
            f"{path.name} has no video stream",
            user_message="The finished file has no video track.",
        )
    if expect_audio and not result.has_audio:
        if strict:
            raise SilentFileError(
                f"{path.name} has no audio stream",
                evidence={"probe": result.summary()},
            )
    if result.duration <= 0 and path.stat().st_size < 1024:
        raise MuxError(
            f"{path.name} is empty",
            user_message="The finished file is empty.",
        )
    return result


@dataclass
class AssembleResult:
    path: Path
    plan: MuxPlan
    probe: Probe
    sidecar_subs: List[Path] = field(default_factory=list)
    seconds: float = 0.0


def assemble_timeout_seconds(*paths: Optional[Path]) -> float:
    """Budget for one mux pass, scaled to the input size.

    A mux is I/O-bound, so assume a very conservative 1 MB/s and clamp the
    result: short enough that a genuinely hung ffmpeg fails the job instead of
    holding it forever, long enough that a large file on a slow disk still
    finishes. Between 10 minutes and 4 hours.
    """
    total = 0
    for item in paths:
        if item is None:
            continue
        try:
            total += Path(item).stat().st_size
        except OSError:
            pass
    return min(14400.0, max(600.0, total / 1_000_000))


def assemble(
    *,
    video: Optional[Path],
    audio: Optional[Path],
    subs: Sequence[SubTrack] = (),
    chapters: Sequence[Dict[str, Any]] = (),
    out_base: Path,
    cfg: MuxConfig,
    workdir: Optional[Path] = None,
    ffmpeg: Optional[str] = None,
    ffprobe: Optional[str] = None,
    pin_container: bool = False,
    on_status: Optional[Any] = None,
) -> AssembleResult:
    """video (+audio +subs +chapters) -> one verified playable file."""
    import time

    started = time.monotonic()
    workdir = workdir or out_base.parent
    workdir.mkdir(parents=True, exist_ok=True)
    video_probe = probe(video, ffprobe=ffprobe) if video else None
    audio_probe = probe(audio, ffprobe=ffprobe) if audio and audio != video else None
    plan = decide_mux_plan(video_probe, audio_probe, subs, cfg, pin_container=pin_container)
    if on_status:
        on_status(plan)

    chapters_file = write_chapters_metadata(chapters, workdir / "chapters.ffmeta") if chapters else None
    out = out_base.with_suffix("." + plan.container)
    args = build_ffmpeg_args(
        plan, video=video, audio=audio, subs=subs, chapters_file=chapters_file, out=out, cfg=cfg
    )
    timeout = assemble_timeout_seconds(video, audio, *(track.path for track in subs))
    try:
        run_ffmpeg(args, ffmpeg=ffmpeg, timeout=timeout)
    except MuxError:
        if plan.audio_action == "copy" and cfg.allow_reencode and plan.expects_audio:
            # Odd codec pairing: retry once with an audio re-encode before failing.
            plan.audio_action = "reencode"
            plan.reasons.append("stream copy failed; retried with audio re-encode")
            args = build_ffmpeg_args(
                plan, video=video, audio=audio, subs=subs, chapters_file=chapters_file, out=out, cfg=cfg
            )
            run_ffmpeg(args, ffmpeg=ffmpeg, timeout=timeout)
        else:
            raise
    result = verify_output(
        out,
        expect_audio=plan.expects_audio,
        expect_video=bool(video),
        strict=cfg.strict_av,
        ffprobe=ffprobe,
    )
    sidecars: List[Path] = []
    if plan.subtitle_mode == "sidecar":
        for track in subs:
            target = out.with_suffix("")
            dest = Path(f"{target}.{track.language or 'und'}{track.path.suffix}")
            try:
                shutil.copyfile(track.path, dest)
                sidecars.append(dest)
            except OSError:
                pass
    return AssembleResult(
        path=out, plan=plan, probe=result, sidecar_subs=sidecars,
        seconds=round(time.monotonic() - started, 3),
    )
