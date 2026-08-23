"""The three acquisition levels.

Level 1  yt-dlp wrapper           - broadest site support, zero extractor code
Level 2  generic signal probe     - format-level parsing only (HLS/DASH/progressive)
Level 3  browser capture          - opt-in, lazily launched, off by default

A level may only ever *fail forward*. DRM and paywall verdicts stop the
pipeline instead of promoting the next level: falling back after a protection
signal would be an attempt to route around it.
"""

from .base import LevelOutcome, LevelContext

__all__ = ["LevelOutcome", "LevelContext"]
