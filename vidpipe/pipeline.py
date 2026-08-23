"""The end-to-end owner: URL -> playable file with audio and subtitles.

Conway's Law countermeasure. This module is deliberately the single place that
holds the success metric, so no seam between "extractor person", "ffmpeg
 person" and "UI person" can produce a silent file. Every level ends here and
nothing reaches the output folder without passing `verify_output`.

Two non-negotiables encoded below:

1. A DRM or paywall verdict ends the job. It never promotes the next level,
   because trying a different technique after a protection signal is exactly
   the thing the constraint map forbids.
2. Files are staged inside the work directory and only moved to the output
   folder after verification. A failed job leaves nothing playable-looking
   behind, and the intermediates stay for retry.
"""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .config import Config, state_dir
from .errors import (
    DrmProtectedError, InsufficientStorageError, JobCancelled, NoMediaFoundError, PaywallError,
    SilentFileError, SnifferUnavailableError, ToolMissingError, VidpipeError,
    is_storage_os_error,
)
from .events import NULL_BUS, EventBus
from .http import HttpClient, SegmentPool
from .manifest import MediaSet, Track
from .media import SubTrack, assemble, probe, verify_output
from .ratelimit import RateLimiter, host_of
from .telemetry import Telemetry
from .levels.base import LevelContext, LevelOutcome, safe_filename
from .levels.level1_ytdlp import Level1Ytdlp
from .levels.level2_generic import Level2Generic
from .levels.level3_sniffer import Level3Sniffer, browser_capture_status
from .ytdlp import YtdlpManager

LEVEL_NAMES = {1: "yt-dlp", 2: "generic parse", 3: "browser capture"}
MEDIA_SUFFIXES = {".mkv", ".mp4", ".webm", ".m4a", ".mp3", ".opus", ".flac", ".mov", ".ts"}


@dataclass
class LevelAttempt:
    """One row of the "why this level" log the UI shows."""

    level: int
    name: str
    status: str            # ok | failed | blocked | skipped
    reason: str = ""
    code: str = ""
    seconds: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level, "name": self.name, "status": self.status,
            "reason": self.reason, "code": self.code, "seconds": self.seconds,
        }


@dataclass
class JobResult:
    url: str
    status: str                       # ok | failed | cancelled
    path: Optional[Path] = None
    level: Optional[int] = None
    title: str = ""
    attempts: List[LevelAttempt] = field(default_factory=list)
    probe: Dict[str, Any] = field(default_factory=dict)
    plan: Dict[str, Any] = field(default_factory=dict)
    subs_available: bool = False
    subs_embedded: bool = False
    sidecars: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    seconds: float = 0.0
    error: Optional[Dict[str, Any]] = None
    workdir: Optional[Path] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url, "status": self.status,
            "path": str(self.path) if self.path else None,
            "level": self.level, "title": self.title,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "probe": self.probe, "plan": self.plan,
            "subs_available": self.subs_available, "subs_embedded": self.subs_embedded,
            "sidecars": self.sidecars, "notes": self.notes, "seconds": self.seconds,
            "error": self.error, "workdir": str(self.workdir) if self.workdir else None,
        }


class Pipeline:
    def __init__(
        self,
        cfg: Config,
        *,
        events: Optional[EventBus] = None,
        telemetry: Optional[Telemetry] = None,
        manager: Optional[YtdlpManager] = None,
        work_root: Optional[Path] = None,
    ) -> None:
        self.cfg = cfg
        self.events = events or NULL_BUS
        self.telemetry = telemetry or Telemetry(None, enabled=False)
        self.work_root = Path(work_root or (state_dir() / "work"))
        self.manager = manager or YtdlpManager(
            cfg.update, state_dir() / "tools", telemetry=self.telemetry
        )

    # ---- level order ---------------------------------------------------
    def planned_order(self, only_level: Optional[int] = None) -> List[int]:
        if only_level:
            return [only_level]
        order = [level for level in self.cfg.pipeline.order if level in LEVEL_NAMES]
        if 3 in order and not self.cfg.sniffer.enabled:
            order = [level for level in order if level != 3]
        return order or [1]

    # ---- main ----------------------------------------------------------
    def run(
        self,
        url: str,
        *,
        only_level: Optional[int] = None,
        job_id: Optional[str] = None,
        cancel: Optional[threading.Event] = None,
        on_status: Optional[Callable[[str], None]] = None,
        capture: Optional[Dict[str, Any]] = None,
    ) -> JobResult:
        started = time.monotonic()
        job_id = job_id or uuid.uuid4().hex[:12]
        workdir = self.work_root / job_id
        workdir.mkdir(parents=True, exist_ok=True)
        limiter = RateLimiter(self.cfg.network)
        client = HttpClient(self.cfg.network, limiter=limiter, telemetry=self.telemetry)
        ctx = LevelContext(
            cfg=self.cfg, client=client,
            pool=SegmentPool(self.cfg.network, client, events=self.events, telemetry=self.telemetry),
            events=self.events, telemetry=self.telemetry, workdir=workdir,
            job_id=job_id, cancel=cancel, capture=capture,
        )
        result = JobResult(url=url, status="failed", workdir=workdir)
        order = self.planned_order(only_level)
        self.events.publish(
            "job_plan", job=job_id, url=url, order=order,
            preset=self.cfg.preset, workers=self.cfg.network.workers,
        )

        def status(message: str) -> None:
            self.events.publish("status", job=job_id, message=message)
            if on_status:
                on_status(message)

        last_error: Optional[VidpipeError] = None
        for level in order:
            if cancel is not None and cancel.is_set():
                result.status = "cancelled"
                result.error = {"code": "cancelled", "user_message": "Job cancelled."}
                return self._finish(result, started, job_id, workdir)
            attempt_started = time.monotonic()
            try:
                outcome = self._run_level(level, url, ctx, status)
                result.attempts.append(
                    LevelAttempt(
                        level=level, name=LEVEL_NAMES[level], status="ok",
                        reason="; ".join(outcome.notes) or "succeeded",
                        seconds=round(time.monotonic() - attempt_started, 3),
                    )
                )
                delivered = self._deliver(outcome, ctx, url, status)
                result.status = "ok"
                result.path = delivered["path"]
                result.level = level
                result.title = outcome.title
                result.probe = delivered["probe"]
                result.plan = delivered["plan"]
                result.subs_available = outcome.subs_available
                result.subs_embedded = delivered["subs_embedded"]
                result.sidecars = delivered["sidecars"]
                result.notes = delivered.get("notes") or []
                return self._finish(result, started, job_id, workdir)
            except JobCancelled as exc:
                result.attempts.append(
                    LevelAttempt(level=level, name=LEVEL_NAMES[level], status="failed",
                                 reason="cancelled", code=exc.code,
                                 seconds=round(time.monotonic() - attempt_started, 3))
                )
                result.status = "cancelled"
                result.error = exc.to_dict()
                return self._finish(result, started, job_id, workdir)
            except (DrmProtectedError, PaywallError) as exc:
                # Hard stop. No fallback, by design.
                result.attempts.append(
                    LevelAttempt(level=level, name=LEVEL_NAMES[level], status="blocked",
                                 reason=exc.user_message, code=exc.code,
                                 seconds=round(time.monotonic() - attempt_started, 3))
                )
                for skipped in order[order.index(level) + 1 :]:
                    result.attempts.append(
                        LevelAttempt(level=skipped, name=LEVEL_NAMES[skipped], status="skipped",
                                     reason="protected content: later levels are not attempted")
                    )
                self.telemetry.event("drm_abort", level=level, host=host_of(url), code=exc.code)
                result.error = exc.to_dict()
                result.status = "failed"
                return self._finish(result, started, job_id, workdir)
            except InsufficientStorageError as exc:
                result.attempts.append(
                    LevelAttempt(level=level, name=LEVEL_NAMES[level], status="failed",
                                 reason=exc.user_message, code=exc.code,
                                 seconds=round(time.monotonic() - attempt_started, 3))
                )
                for skipped in order[order.index(level) + 1 :]:
                    result.attempts.append(
                        LevelAttempt(level=skipped, name=LEVEL_NAMES[skipped], status="skipped",
                                     reason="storage limit: retrying another level cannot help")
                    )
                result.error = exc.to_dict()
                result.status = "failed"
                return self._finish(result, started, job_id, workdir)
            except SilentFileError as exc:
                self.telemetry.event("silent_file_blocked", level=level, host=host_of(url))
                result.attempts.append(
                    LevelAttempt(level=level, name=LEVEL_NAMES[level], status="failed",
                                 reason=exc.user_message, code=exc.code,
                                 seconds=round(time.monotonic() - attempt_started, 3))
                )
                last_error = exc
            except VidpipeError as exc:
                result.attempts.append(
                    LevelAttempt(level=level, name=LEVEL_NAMES[level], status="failed",
                                 reason=exc.user_message, code=exc.code,
                                 seconds=round(time.monotonic() - attempt_started, 3))
                )
                last_error = exc
            except Exception as exc:  # noqa: BLE001 - never crash the queue
                last_error = NoMediaFoundError(f"{type(exc).__name__}: {exc}")
                result.attempts.append(
                    LevelAttempt(level=level, name=LEVEL_NAMES[level], status="failed",
                                 reason=f"unexpected {type(exc).__name__}", code="internal",
                                 seconds=round(time.monotonic() - attempt_started, 3))
                )

        if 3 not in order and not self.cfg.sniffer.enabled:
            result.attempts.append(
                LevelAttempt(level=3, name=LEVEL_NAMES[3], status="skipped",
                             reason="browser capture is off; enable it with --allow-sniffer")
            )
        result.status = "failed"
        result.error = (last_error or NoMediaFoundError("no level produced media")).to_dict()
        return self._finish(result, started, job_id, workdir)

    # ---- levels --------------------------------------------------------
    def _run_level(
        self, level: int, url: str, ctx: LevelContext, status: Callable[[str], None]
    ) -> LevelOutcome:
        staging = ctx.workdir / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        if level == 1:
            status("Level 1: asking yt-dlp")
            return Level1Ytdlp(ctx, self.manager).run(url, staging)
        if level == 2:
            status("Level 2: reading the page for media signals")
            return Level2Generic(ctx).run(url, staging)
        if level == 3:
            status("Level 3: watching a real browser session")
            return Level3Sniffer(ctx).run(url, staging)
        raise NoMediaFoundError(f"unknown level {level}")

    # ---- delivery ------------------------------------------------------
    def _deliver(
        self, outcome: LevelOutcome, ctx: LevelContext, url: str, status: Callable[[str], None]
    ) -> Dict[str, Any]:
        if outcome.media is not None:
            return self._assemble_media(outcome, ctx, url, status)
        if outcome.path is None:
            raise NoMediaFoundError("level returned neither a file nor a media set")
        return self._verify_finished_file(outcome, ctx, url, status)

    def _verify_finished_file(
        self, outcome: LevelOutcome, ctx: LevelContext, url: str, status: Callable[[str], None]
    ) -> Dict[str, Any]:
        """Level 1 already muxed. Trust nothing: probe, repair if silent."""
        status("Checking the file has both video and audio")
        path = outcome.path
        assert path is not None
        try:
            result = verify_output(
                path, expect_audio=outcome.expects_audio,
                expect_video=not self.cfg.audio_only(), strict=self.cfg.mux.strict_av,
            )
        except SilentFileError:
            self.telemetry.event("silent_file_detected", level=outcome.level, host=host_of(url))
            status("No audio track found - fetching audio and remuxing")
            audio = Level1Ytdlp(ctx, self.manager).repair_audio(url, ctx.workdir / "repair")
            if audio is None:
                raise
            usable_subs, unreadable_subs = self._usable_subs(outcome.subs)
            assembled = assemble(
                video=path, audio=audio, subs=usable_subs,
                chapters=outcome.chapters,
                out_base=(ctx.workdir / "staging" / f"{safe_filename(outcome.title or path.stem)}-fixed"),
                cfg=self.cfg.mux, workdir=ctx.workdir,
            )
            self.telemetry.event("silent_file_repaired", level=outcome.level, host=host_of(url))
            final = self._move_to_output(assembled.path, outcome.title or path.stem)
            notes = []
            if unreadable_subs:
                notes.append("Left out unreadable subtitle track(s): " + ", ".join(unreadable_subs))
            return {
                "path": final, "probe": assembled.probe.summary(),
                "plan": assembled.plan.to_dict(),
                "subs_embedded": bool(assembled.probe.subtitle_count),
                "sidecars": [str(item) for item in assembled.sidecar_subs],
                "notes": notes,
            }
        final = self._move_to_output(path, outcome.title or path.stem)
        sidecars = [str(self._move_to_output(track.path, track.path.stem, keep_suffix=True))
                    for track in outcome.subs if self.cfg.subtitles.keep_sidecar]
        return {
            "path": final, "probe": result.summary(),
            "plan": {"container": final.suffix.lstrip("."), "video_action": "none",
                     "audio_action": "none", "reasons": ["yt-dlp produced the muxed file"],
                     "subtitle_mode": "copy" if result.subtitle_count else "sidecar"},
            "subs_embedded": bool(result.subtitle_count),
            "sidecars": sidecars,
        }

    def _assemble_media(
        self, outcome: LevelOutcome, ctx: LevelContext, url: str, status: Callable[[str], None]
    ) -> Dict[str, Any]:
        media = outcome.media
        assert media is not None
        tracks_dir = ctx.workdir / "tracks"
        video_path: Optional[Path] = None
        audio_path: Optional[Path] = None
        subs: List[SubTrack] = []

        if media.video is not None:
            status(f"Downloading video ({len(media.video.segments) or 1} part(s))")
            video_path = ctx.pool.download_track(
                media.video, tracks_dir / "video", job_id=ctx.job_id, referer=url, cancel=ctx.cancel
            )
        if media.audio is not None:
            status(f"Downloading audio ({len(media.audio.segments) or 1} part(s))")
            audio_path = ctx.pool.download_track(
                media.audio, tracks_dir / "audio", job_id=ctx.job_id, referer=url, cancel=ctx.cancel
            )
        dropped_subs: List[str] = []
        for index, track in enumerate(media.subtitles):
            try:
                path = ctx.pool.download_track(
                    track, tracks_dir / f"sub{index}", job_id=ctx.job_id, referer=url,
                    cancel=ctx.cancel,
                )
            except VidpipeError as exc:
                # A subtitle must never fail the job - but a silent skip made
                # users believe the track was embedded when it never arrived.
                label = track.language or "und"
                dropped_subs.append(f"{label}: {exc.user_message or exc.code}")
                status(f"Keeping the video; subtitle '{label}' could not be fetched")
                self.events.publish(
                    "warning", job=ctx.job_id,
                    message=f"Subtitle '{label}' could not be downloaded ({exc.code}); the video is kept.",
                )
                continue
            subs.append(SubTrack(path=path, language=track.language or "und", name=track.name))

        if video_path is None and audio_path is None:
            raise NoMediaFoundError("nothing was downloaded")
        status("Merging video and audio")
        out_base = ctx.workdir / "staging" / safe_filename(outcome.title or "video")
        out_base.parent.mkdir(parents=True, exist_ok=True)
        usable_subs, unreadable_subs = self._usable_subs(subs)
        assembled = assemble(
            video=video_path, audio=audio_path, subs=usable_subs,
            chapters=outcome.chapters, out_base=out_base, cfg=self.cfg.mux,
            workdir=ctx.workdir,
            on_status=lambda plan: status(
                f"Merging: video {plan.video_action}, audio {plan.audio_action} -> {plan.container}"
            ),
        )
        if media.expects_audio and not assembled.probe.has_audio:
            self.telemetry.event(
                "silent_file_detected", level=outcome.level, host=host_of(url),
                declared_audio=True,
            )
            if self.cfg.mux.strict_av:
                raise SilentFileError(
                    "the manifest declared audio but the assembled file has none",
                    evidence={"media": media.summary()},
                )
            self.events.publish(
                "warning",
                message="Delivering a video-only file: the declared audio track could not be fetched.",
            )
        final = self._move_to_output(assembled.path, outcome.title or "video")
        sidecars = [
            str(self._move_to_output(item, item.stem, keep_suffix=True))
            for item in assembled.sidecar_subs
        ]
        notes: List[str] = []
        if dropped_subs:
            notes.append("Kept the video without subtitle track(s): " + "; ".join(dropped_subs))
        if unreadable_subs:
            notes.append("Left out unreadable subtitle track(s): " + ", ".join(unreadable_subs))
        return {
            "path": final, "probe": assembled.probe.summary(),
            "plan": assembled.plan.to_dict(),
            "subs_embedded": bool(assembled.probe.subtitle_count),
            "sidecars": sidecars,
            "notes": notes,
        }

    def _usable_subs(self, subs: List[SubTrack]) -> Tuple[List[SubTrack], List[str]]:
        """Drop unreadable subtitle files so they cannot break the mux.

        Every drop is reported: telemetry, a warning event, and a returned
        list of language labels for the job notes. An empty file used to skip
        past even the telemetry, so it counts as a drop now too.
        """
        usable: List[SubTrack] = []
        dropped: List[str] = []
        for track in subs:
            try:
                if track.path.stat().st_size == 0:
                    raise OSError("empty subtitle file")
                probe(track.path)
            except Exception:  # noqa: BLE001
                label = track.language or "und"
                self.telemetry.event("subtitle_dropped", language=label)
                self.events.publish(
                    "warning",
                    message=f"Subtitle '{label}' was unreadable and was left out.",
                )
                dropped.append(label)
                continue
            usable.append(track)
        return usable, dropped

    def _move_to_output(self, source: Path, title: str, keep_suffix: bool = False) -> Path:
        out_dir = self.cfg.output_path()
        out_dir.mkdir(parents=True, exist_ok=True)
        stem = safe_filename(title or source.stem)
        target = out_dir / f"{stem}{source.suffix}" if not keep_suffix else out_dir / source.name
        counter = 2
        while target.exists():
            target = out_dir / f"{target.stem} ({counter}){source.suffix}"
            counter += 1
        try:
            shutil.move(str(source), str(target))
        except OSError as exc:
            if is_storage_os_error(exc):
                raise InsufficientStorageError(
                    f"{type(exc).__name__} while moving {source} to {target}: {exc}",
                    evidence={"errno": exc.errno},
                ) from exc
            raise
        return target

    # ---- bookkeeping ---------------------------------------------------
    def _finish(
        self, result: JobResult, started: float, job_id: str, workdir: Path
    ) -> JobResult:
        result.seconds = round(time.monotonic() - started, 3)
        self.telemetry.event(
            "job_finished",
            host=host_of(result.url),
            level=result.level,
            status=result.status,
            expected_av=bool(result.probe.get("has_video")) if result.probe else None,
            has_audio=result.probe.get("has_audio"),
            has_video=result.probe.get("has_video"),
            subs_available=result.subs_available,
            subs_embedded=result.subs_embedded,
            error_code=(result.error or {}).get("code"),
            time_to_playable_s=result.seconds,
            attempts=[attempt.to_dict() for attempt in result.attempts],
        )
        self.events.publish(
            "job_done", job=job_id, status=result.status,
            path=str(result.path) if result.path else None,
            level=result.level, seconds=result.seconds,
            error=result.error, attempts=[a.to_dict() for a in result.attempts],
        )
        if result.status == "ok" and not self.cfg.pipeline.keep_workdir:
            shutil.rmtree(workdir, ignore_errors=True)
            result.workdir = None
        return result

    # ---- diagnostics ---------------------------------------------------
    def doctor(self) -> Dict[str, Any]:
        from .media import find_tool

        report: Dict[str, Any] = {"ok": True, "checks": []}

        def add(name: str, ok: bool, detail: str, fix: str = "") -> None:
            report["checks"].append({"name": name, "ok": ok, "detail": detail, "fix": fix})
            if not ok:
                report["ok"] = False

        for tool in ("ffmpeg", "ffprobe"):
            try:
                add(tool, True, find_tool(tool))
            except ToolMissingError as exc:
                add(tool, False, exc.detail, exc.remediation)
        state = self.manager.state()
        age = state.age_days
        stale = age is not None and age > self.cfg.update.max_age_days_warn
        add(
            "yt-dlp",
            state.path is not None and not stale,
            f"{state.version} ({state.source}, {age:.1f} days old)" if age is not None
            else f"{state.version} ({state.source})",
            "Run `vidpipe update --now`" if state.path is None or stale else "",
        )
        try:
            sniffer_status = browser_capture_status(self.cfg.sniffer)
        except Exception as exc:  # noqa: BLE001
            sniffer_status = {
                "ready": False, "detail": "readiness check failed",
                "fix": "Run install-browser-capture.bat, then restart Vidpipe.",
                "error": f"{type(exc).__name__}: {exc}",
            }
        report["checks"].append({
            "name": "browser capture (optional)",
            "ok": True,
            "ready": bool(sniffer_status.get("ready")),
            "detail": str(sniffer_status.get("detail") or "unavailable")
            + (", enabled" if self.cfg.sniffer.enabled else ", disabled"),
            "fix": "" if sniffer_status.get("ready") else str(sniffer_status.get("fix") or ""),
            "browser": sniffer_status.get("browser"),
            "source": sniffer_status.get("source"),
        })
        out_dir = self.cfg.output_path()
        writable = True
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            probe_file = out_dir / ".vidpipe-write-test"
            probe_file.write_text("ok", encoding="utf-8")
            probe_file.unlink()
        except OSError as exc:
            writable = False
            add("output folder", False, f"{out_dir}: {exc}", "Pick a writable folder in Settings")
        if writable:
            add("output folder", True, str(out_dir))
        warnings = self.cfg.clamp()
        report["warnings"] = warnings
        report["config"] = self.cfg.summary()
        report["ytdlp"] = state.to_dict()
        return report
