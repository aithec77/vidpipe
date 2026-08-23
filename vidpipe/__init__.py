"""Vidpipe - a three-level media downloader that refuses to ship a silent file.

Level 1: yt-dlp wrapper (no custom extractors, ever).
Level 2: generic signal probe (<video>, .m3u8, .mpd, JSON-LD, og:video, JSON scan).
Level 3: lazy browser sniffer (opt-in, off by default).

Hard boundaries enforced in code, not in docs:
* DRM (Widevine / PlayReady / FairPlay / cenc) is detected and aborts the job.
  There is no fallback path around a protection measure.
* No paid-subscription bypass. No credential stuffing, no cookie harvesting.
"""

__version__ = "0.13.0"
APP_TITLE = "Vidpipe"

__all__ = ["__version__", "APP_TITLE"]
