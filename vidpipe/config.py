"""Configuration, presets and persistence.

Design notes
------------
* Defaults are deliberately conservative: 4 segment workers, 3 per domain.
  "Max speed by default" is on the anti-pattern watchlist because it buys
  seconds and pays with HTTP 429/403 bans.
* Container defaults to Matroska: it accepts every codec combination yt-dlp
  can hand us, so the mux step is a stream copy in the overwhelming majority
  of jobs. MP4 stays available for device compatibility, at the price of
  occasional audio/subtitle transcoding.
* Level 3 (browser sniffer) is opt-in. An always-on Chromium is bloat.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_DIR_NAME = "Vidpipe"
DEFAULT_PORT = 8677

# Above this, the user must explicitly accept the ban risk.
SAFE_WORKER_CEILING = 8
HARD_WORKER_CEILING = 32

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/127.0.0.0 Safari/537.36"
)

QUALITY_HEIGHTS: Dict[str, Optional[int]] = {
    "best": None,
    "2160p": 2160,
    "1440p": 1440,
    "1080p": 1080,
    "720p": 720,
    "480p": 480,
    "360p": 360,
    "audio": 0,
}


def state_dir() -> Path:
    override = os.environ.get("VIDPIPE_HOME")
    if override:
        return Path(override).expanduser()
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return Path(base) / APP_DIR_NAME
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "vidpipe"
    return Path(os.path.expanduser("~")) / ".local" / "state" / "vidpipe"


def config_path() -> Path:
    return state_dir() / "config.json"


def default_output_dir() -> Path:
    override = os.environ.get("VIDPIPE_OUTPUT")
    if override:
        return Path(override).expanduser()
    home = Path(os.path.expanduser("~"))
    downloads = home / "Downloads"
    return (downloads if downloads.is_dir() else home) / APP_DIR_NAME


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _assign(obj: Any, key: str, value: Any) -> None:
    """Type-coerce an incoming JSON value against the current default."""
    if not hasattr(obj, key):
        return
    current = getattr(obj, key)
    try:
        if isinstance(current, bool):
            setattr(obj, key, _as_bool(value))
        elif isinstance(current, int) and value is not None:
            setattr(obj, key, int(value))
        elif isinstance(current, float) and value is not None:
            setattr(obj, key, float(value))
        elif isinstance(current, list):
            if isinstance(value, str):
                value = [part.strip() for part in value.split(",") if part.strip()]
            setattr(obj, key, list(value))
        else:
            setattr(obj, key, value)
    except (TypeError, ValueError):
        pass  # keep the default rather than crash on a hand-edited config


def _merge(obj: Any, data: Optional[Dict[str, Any]]) -> None:
    for key, value in (data or {}).items():
        _assign(obj, key, value)


SECTION_NAMES = ("network", "mux", "subtitles", "update", "sniffer", "pipeline")

# `summary()` hands the UI a *flat* view of the settings that change behaviour.
# Anything able to read that shape must be able to write it back. `_assign`
# silently returns when the target has no such attribute, so a flat payload
# like {"container": "mp4"} used to disappear without a word and the UI snapped
# straight back to the stored value. Map the flat names onto their sections.
FLAT_ALIASES: Dict[str, Any] = {
    "container": ("mux", "container"),
    "strict_av": ("mux", "strict_av"),
    "workers": ("network", "workers"),
    "per_domain_workers": ("network", "per_domain_workers"),
    "requests_per_second": ("network", "requests_per_second"),
    "max_bytes_per_second": ("network", "max_bytes_per_second"),
    "acknowledged_risk": ("network", "acknowledged_risk"),
    "subtitles": ("subtitles", "enabled"),
    "chapters": ("subtitles", "chapters"),
    "languages": ("subtitles", "languages"),
    "sniffer": ("sniffer", "enabled"),
    "sniffer_enabled": ("sniffer", "enabled"),
    "sniffer_headless": ("sniffer", "headless"),
    "order": ("pipeline", "order"),
    "update_channel": ("update", "channel"),
}


def normalize_config_input(data: Optional[Dict[str, Any]]) -> "tuple[Dict[str, Any], List[str]]":
    """Accept both config shapes and report what matched nothing.

    Nested (`to_dict()`) and flat (`summary()`) payloads are both valid input.
    An explicit nested section always wins over a flat alias for the same
    field, so {"container": "mkv", "mux": {"container": "mp4"}} means mp4.
    Unknown keys are returned instead of dropped, so the caller can tell the
    user rather than pretending the setting was saved.
    """
    incoming = dict(data or {})
    flat: Dict[str, Dict[str, Any]] = {}
    nested: Dict[str, Dict[str, Any]] = {}
    result: Dict[str, Any] = {}
    unknown: List[str] = []
    top_level = set(Config.__dataclass_fields__) - set(SECTION_NAMES)
    for key, value in incoming.items():
        alias = FLAT_ALIASES.get(key)
        if key in SECTION_NAMES and isinstance(value, dict):
            nested.setdefault(key, {}).update(value)
        elif key in top_level:
            result[key] = value
        elif alias is not None and not isinstance(value, dict):
            flat.setdefault(alias[0], {})[alias[1]] = value
        else:
            unknown.append(key)
    for section, values in flat.items():
        result[section] = dict(values)
    for section, values in nested.items():
        merged = dict(result.get(section) or {})
        merged.update(values)
        result[section] = merged
    return result, unknown


@dataclass
class NetworkConfig:
    workers: int = 4               # total parallel segment fetches
    per_domain_workers: int = 3    # never hammer one host with everything
    requests_per_second: float = 4.0
    burst: int = 6
    max_bytes_per_second: int = 0  # 0 = unlimited
    connect_timeout: float = 15.0
    read_timeout: float = 60.0
    retries: int = 5
    backoff_base: float = 0.8
    backoff_max: float = 30.0
    chunk_size: int = 262144
    user_agent: str = DEFAULT_UA
    acknowledged_risk: bool = False  # required to exceed SAFE_WORKER_CEILING
    adaptive: bool = True            # halve a domain's rate after 429/403


@dataclass
class MuxConfig:
    container: str = "mkv"          # mkv | mp4
    allow_reencode: bool = True
    audio_fallback_codec: str = "aac"
    audio_fallback_bitrate: str = "192k"
    loudnorm: bool = False
    strict_av: bool = True          # block silent files instead of delivering them
    keep_intermediates_on_failure: bool = True
    faststart: bool = True          # mp4 only


@dataclass
class SubtitleConfig:
    enabled: bool = True
    auto_generated: bool = True
    languages: List[str] = field(default_factory=lambda: ["ru", "en"])
    embed: bool = True
    keep_sidecar: bool = True
    chapters: bool = True


@dataclass
class UpdateConfig:
    channel: str = "managed"        # managed | delegate | off
    check_on_launch: bool = True
    interval_hours: int = 24
    keep_versions: int = 2          # current + N-1 for rollback
    max_age_days_warn: int = 7
    repo: str = "yt-dlp/yt-dlp"
    allow_prerelease: bool = False
    defer_while_busy: bool = True   # never interrupt an in-flight download


@dataclass
class SnifferConfig:
    enabled: bool = False           # lazy + opt-in; no always-on Chromium
    headless: bool = True
    timeout_s: float = 45.0
    play_attempt: bool = True
    min_media_bytes: int = 0       # no file-size limit; optional false-positive filter only
    user_agent: Optional[str] = None
    # Optional explicit Chrome/Chromium/Edge executable.  If empty, Level 3
    # tries VIDPIPE_CHROMIUM, PATH, common Windows locations, then the browser
    # installed by `playwright install chromium`.
    executable_path: Optional[str] = None


@dataclass
class PipelineConfig:
    order: List[int] = field(default_factory=lambda: [1, 2, 3])
    stop_on_drm: bool = True        # do not route around a protection measure
    level1_probe_first: bool = True  # metadata probe catches DRM before bytes move
    max_job_concurrency: int = 2
    keep_workdir: bool = False
    max_html_bytes: int = 3_000_000   # Level 2 reads markup, not whole media
    max_level2_candidates: int = 6
    sniffer_settle_seconds: float = 6.0


@dataclass
class Config:
    output_dir: str = field(default_factory=lambda: str(default_output_dir()))
    preset: str = "balanced"
    quality: str = "best"
    filename_template: str = "%(title)s [%(id)s].%(ext)s"
    telemetry_enabled: bool = True   # local JSONL only, never uploaded
    server_port: int = DEFAULT_PORT
    open_browser: bool = True
    network: NetworkConfig = field(default_factory=NetworkConfig)
    mux: MuxConfig = field(default_factory=MuxConfig)
    subtitles: SubtitleConfig = field(default_factory=SubtitleConfig)
    update: UpdateConfig = field(default_factory=UpdateConfig)
    sniffer: SnifferConfig = field(default_factory=SnifferConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)

    # ---- serialisation -------------------------------------------------
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[Dict[str, Any]], *,
                  clamp: bool = True) -> "Config":
        cfg = cls()
        data, _unknown = normalize_config_input(data)
        for section in SECTION_NAMES:
            _merge(getattr(cfg, section), data.pop(section, None))
        _merge(cfg, data)
        # clamp() returns the list of corrections it had to make. Swallowing
        # that list here is why asking for 12 workers quietly became 8 with no
        # explanation. `clamp=False` lets a caller run it and keep the
        # warnings; the default keeps every existing caller unchanged.
        if clamp:
            cfg.clamp()
        return cfg

    @classmethod
    def load(cls, path: Optional[Path] = None) -> "Config":
        path = Path(path) if path else config_path()
        if not path.is_file():
            return cls()
        try:
            return cls.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            # A broken config must never stop a download.
            return cls()

    def save(self, path: Optional[Path] = None) -> Path:
        path = Path(path) if path else config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)  # atomic: a killed process cannot corrupt settings
        return path

    # ---- presets ------------------------------------------------------
    def apply_preset(self, name: str) -> "Config":
        key = name.strip().lower()
        if key not in PRESETS:
            raise ValueError(f"unknown preset {name!r}; choose from {sorted(PRESETS)}")
        for section, values in PRESETS[key].items():
            if section == "_root":
                _merge(self, values)
            else:
                _merge(getattr(self, section), values)
        self.preset = key
        self.clamp()
        return self

    # ---- validation ---------------------------------------------------
    def clamp(self) -> List[str]:
        warnings: List[str] = []
        net = self.network
        net.workers = max(1, min(HARD_WORKER_CEILING, int(net.workers)))
        if net.workers > SAFE_WORKER_CEILING and not net.acknowledged_risk:
            warnings.append(
                f"workers={net.workers} exceeds the safe ceiling of {SAFE_WORKER_CEILING}; "
                f"clamped. Pass --i-accept-ban-risk to go higher."
            )
            net.workers = SAFE_WORKER_CEILING
        net.per_domain_workers = max(1, min(net.per_domain_workers, net.workers))
        net.requests_per_second = max(0.1, float(net.requests_per_second))
        net.burst = max(1, int(net.burst))
        net.retries = max(0, min(20, int(net.retries)))
        net.chunk_size = max(16384, int(net.chunk_size))
        net.max_bytes_per_second = max(0, int(net.max_bytes_per_second))
        # TokenBucket.take() has no deadline and no cancel check, so a rate of
        # a few bytes per second turns one 256 KiB chunk into hours of
        # uninterruptible sleep - an unstoppable "download" that ignores
        # Cancel. Anything slower than one chunk per ~16 s is refused.
        if 0 < net.max_bytes_per_second < 16384:
            warnings.append(
                f"max_bytes_per_second={net.max_bytes_per_second} is too slow to stay"
                f" cancellable; raised to 16384 (16 KiB/s)."
            )
            net.max_bytes_per_second = 16384
        self.sniffer.min_media_bytes = max(0, int(self.sniffer.min_media_bytes))

        if self.mux.container not in {"mkv", "mp4"}:
            warnings.append(f"container {self.mux.container!r} unsupported; using mkv")
            self.mux.container = "mkv"
        if self.quality not in QUALITY_HEIGHTS:
            warnings.append(f"quality {self.quality!r} unknown; using best")
            self.quality = "best"
        if self.update.channel not in {"managed", "delegate", "off"}:
            warnings.append(f"update channel {self.update.channel!r} unknown; using managed")
            self.update.channel = "managed"
        self.update.keep_versions = max(1, min(10, int(self.update.keep_versions)))

        order = [int(level) for level in self.pipeline.order if int(level) in (1, 2, 3)]
        deduped: List[int] = []
        for level in order:
            if level not in deduped:
                deduped.append(level)
        # Enabling the component must be sufficient.  Previously a per-job UI
        # override could set sniffer.enabled=True while the inherited preset
        # still had order [1, 2], making the checkbox a no-op.
        if self.sniffer.enabled and 3 not in deduped:
            deduped.append(3)
        self.pipeline.order = deduped or [1, 2, 3]
        self.pipeline.max_job_concurrency = max(1, min(8, int(self.pipeline.max_job_concurrency)))
        self.server_port = max(1024, min(65535, int(self.server_port)))
        if not self.subtitles.languages:
            self.subtitles.languages = ["en"]
        return warnings

    # ---- helpers ------------------------------------------------------
    def quality_height(self) -> Optional[int]:
        return QUALITY_HEIGHTS.get(self.quality)

    def audio_only(self) -> bool:
        return self.quality == "audio"

    def output_path(self) -> Path:
        return Path(self.output_dir).expanduser()

    def summary(self) -> Dict[str, Any]:
        """Small, UI-friendly view of the settings that change behaviour."""
        return {
            "preset": self.preset,
            "quality": self.quality,
            "container": self.mux.container,
            "workers": self.network.workers,
            "per_domain_workers": self.network.per_domain_workers,
            "requests_per_second": self.network.requests_per_second,
            "max_bytes_per_second": self.network.max_bytes_per_second,
            # Without this the UI cannot explain why 12 workers became 8.
            "acknowledged_risk": self.network.acknowledged_risk,
            "subtitles": self.subtitles.enabled,
            "chapters": self.subtitles.chapters,
            "strict_av": self.mux.strict_av,
            # `sniffer` is kept as a compatibility alias for the original UI;
            # `sniffer_enabled` is the unambiguous public field.
            "sniffer": self.sniffer.enabled,
            "sniffer_enabled": self.sniffer.enabled,
            "sniffer_headless": self.sniffer.headless,
            "order": list(self.pipeline.order),
            "output_dir": self.output_dir,
            "update_channel": self.update.channel,
        }


# Preset profiles. "one-click success" beats a settings tour.
PRESETS: Dict[str, Dict[str, Dict[str, Any]]] = {
    "safe": {
        "network": {
            "workers": 2,
            "per_domain_workers": 1,
            "requests_per_second": 1.0,
            "burst": 2,
            "retries": 6,
        },
        "sniffer": {"enabled": False},
        "pipeline": {"order": [1, 2], "max_job_concurrency": 1},
    },
    "balanced": {
        "network": {
            "workers": 4,
            "per_domain_workers": 3,
            "requests_per_second": 4.0,
            "burst": 6,
            "retries": 5,
        },
        "sniffer": {"enabled": False},
        "pipeline": {"order": [1, 2], "max_job_concurrency": 2},
    },
    "fast": {
        "network": {
            "workers": 8,
            "per_domain_workers": 6,
            "requests_per_second": 10.0,
            "burst": 12,
            "retries": 4,
        },
        "sniffer": {"enabled": False},
        "pipeline": {"order": [1, 2], "max_job_concurrency": 3},
    },
    "max-compat": {
        "_root": {"quality": "best"},
        "network": {
            "workers": 3,
            "per_domain_workers": 2,
            "requests_per_second": 2.0,
            "burst": 4,
            "retries": 8,
        },
        "mux": {"container": "mkv", "allow_reencode": True},
        "sniffer": {"enabled": True},
        "pipeline": {"order": [1, 2, 3], "max_job_concurrency": 1},
    },
}

PRESET_DESCRIPTIONS = {
    "safe": "2 workers, 1 req/s per host. Slowest, least likely to get you blocked.",
    "balanced": "Default. 4 workers, 3 per host. Fast enough, no ban signal in testing.",
    "fast": "8 workers. Use on your own infrastructure or on hosts you know tolerate it.",
    "max-compat": "Slow and stubborn: all three levels, browser capture on, mkv, re-encode allowed.",
}
