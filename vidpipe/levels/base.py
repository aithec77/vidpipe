"""Shared level plumbing: a uniform outcome object and a shared context."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import Config
from ..events import EventBus
from ..http import HttpClient, SegmentPool
from ..manifest import MediaSet
from ..media import SubTrack
from ..telemetry import Telemetry

WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5",
    "COM6", "COM7", "COM8", "COM9", "LPT1", "LPT2", "LPT3", "LPT4",
    "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


def safe_filename(name: str, fallback: str = "video", max_length: int = 120) -> str:
    """Windows-safe, cross-platform filename. Packaging target is Windows first."""
    cleaned = re.sub(r"[\\/:*?\"<>|\x00-\x1f]", " ", name or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if not cleaned:
        cleaned = fallback
    if cleaned.split(".")[0].upper() in WINDOWS_RESERVED:
        cleaned = f"_{cleaned}"
    return cleaned[:max_length].strip(" .") or fallback


@dataclass
class LevelContext:
    """Everything a level is allowed to touch."""

    cfg: Config
    client: HttpClient
    pool: SegmentPool
    events: EventBus
    telemetry: Telemetry
    workdir: Path
    job_id: str = ""
    cancel: Optional[threading.Event] = None
    # A Chrome extension can hand Level 3 clear media URLs observed in the
    # user's current tab.  It deliberately contains no cookies or auth headers.
    capture: Optional[Dict[str, Any]] = None

    def cancelled(self) -> bool:
        return bool(self.cancel and self.cancel.is_set())


@dataclass
class LevelOutcome:
    """What a level hands back to the pipeline.

    Level 1 returns a finished file (yt-dlp muxes itself); Levels 2 and 3
    return a MediaSet that the media assembly service turns into a file.
    Either way the pipeline verifies the result before delivery.
    """

    level: int
    status: str = "ok"                 # ok | no_media | error
    path: Optional[Path] = None
    media: Optional[MediaSet] = None
    title: str = ""
    info: Dict[str, Any] = field(default_factory=dict)
    subs: List[SubTrack] = field(default_factory=list)
    chapters: List[Dict[str, Any]] = field(default_factory=list)
    expects_audio: bool = True
    subs_available: bool = False
    already_muxed: bool = False
    notes: List[str] = field(default_factory=list)
    seconds: float = 0.0

    def summary(self) -> Dict[str, Any]:
        return {
            "level": self.level,
            "status": self.status,
            "title": self.title,
            "path": str(self.path) if self.path else None,
            "media": self.media.summary() if self.media else None,
            "subs": len(self.subs),
            "chapters": len(self.chapters),
            "notes": self.notes,
            "seconds": self.seconds,
        }
