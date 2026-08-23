"""Error taxonomy with stable codes and user-facing messages.

Every failure the user can see has: a stable ``code`` (for telemetry and
support), a short ``user_message`` (what happened), and ``remediation``
(what to do next). Generic "download failed" is on the anti-pattern
watchlist, so the base class forces all three.
"""

from __future__ import annotations

import errno
from typing import Any, Dict, Optional

POLICY_URL = "https://github.com/vidpipe/vidpipe/blob/main/POLICY.md"
STORAGE_ERRNOS = {errno.ENOSPC, errno.EFBIG, getattr(errno, "EDQUOT", 122)}
STORAGE_TEXT_MARKERS = (
    "no space left on device", "disk quota exceeded", "file too large",
    "not enough space on the disk", "there is not enough space on the disk",
)


def is_storage_os_error(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and exc.errno in STORAGE_ERRNOS


def text_has_storage_failure(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in STORAGE_TEXT_MARKERS)


class VidpipeError(Exception):
    code = "UNKNOWN"
    user_message = "Something went wrong."
    remediation = "Run `vidpipe doctor` and check the job log."
    retryable = False

    def __init__(
        self,
        detail: str = "",
        *,
        user_message: Optional[str] = None,
        remediation: Optional[str] = None,
        evidence: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.detail = detail
        if user_message:
            self.user_message = user_message
        if remediation:
            self.remediation = remediation
        self.evidence = evidence or {}
        super().__init__(detail or self.user_message)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "user_message": self.user_message,
            "remediation": self.remediation,
            "detail": self.detail,
            "retryable": self.retryable,
            "evidence": self.evidence,
        }


class DrmProtectedError(VidpipeError):
    """Hard stop. Never fall back to another level after this."""

    code = "DRM_PROTECTED"
    user_message = "DRM protected - this stream cannot be downloaded."
    remediation = f"Vidpipe does not remove DRM. See the policy: {POLICY_URL}"


class PaywallError(VidpipeError):
    code = "AUTH_REQUIRED"
    user_message = "This media is behind a login or paid subscription."
    remediation = (
        "Vidpipe does not bypass paywalls. Use content you are entitled to "
        "download and that the site's terms allow."
    )


class NoMediaFoundError(VidpipeError):
    code = "NO_MEDIA_FOUND"
    user_message = "No downloadable media was found at this URL."
    remediation = (
        "Try `--allow-sniffer` (browser capture), or check that the page really "
        "plays a video without logging in."
    )
    retryable = True


class ManifestError(VidpipeError):
    code = "MANIFEST_UNSUPPORTED"
    user_message = "The streaming manifest uses a layout Vidpipe cannot assemble."
    remediation = "Level 1 (yt-dlp) handles more manifest shapes - try `--only-level 1`."


class EncryptedStreamError(ManifestError):
    """AES-128 HLS: legal to fetch, but the generic parser cannot decrypt it.

    Deliberately *not* a DRM error and deliberately *not* in HARD_STOP_CODES.
    AES-128 is plain transport encryption, not a protection measure, and Level 1
    (yt-dlp) handles it natively - so the pipeline must stay free to fall through
    to Level 1 instead of reporting this as "no media found".

    Subclasses ManifestError on purpose. Before this existed, AES-128 raised a
    plain ManifestError, and two call sites rely on that branch to move on to the
    next candidate: `manifest.py` when probing variants and `level2_generic.py`
    when walking discovered candidates. Inheriting keeps that control flow and
    any third-party `except ManifestError` intact, while `code` still reports the
    accurate ENCRYPTED_STREAM instead of a misleading MANIFEST_UNSUPPORTED.
    """

    code = "ENCRYPTED_STREAM"
    user_message = (
        "This stream is AES-128 encrypted, which the generic parser cannot decrypt."
    )
    remediation = (
        "Level 1 (yt-dlp) supports AES-128 HLS natively. Retry without "
        "`--only-level 2` / `--only-level 3`."
    )
    retryable = True


class SegmentDownloadError(VidpipeError):
    code = "SEGMENT_FAILED"
    user_message = "One or more media segments could not be downloaded."
    remediation = "Retry the job; if it repeats, lower speed with `--preset safe`."
    retryable = True


class InsufficientStorageError(VidpipeError):
    code = "STORAGE_FULL"
    user_message = "There is not enough usable disk space for this video."
    remediation = (
        "Free space or move Vidpipe's output/work folders to a larger NTFS or exFAT volume. "
        "FAT32 cannot store a single file larger than 4 GB. Then retry; the partial download "
        "will resume when the server supports HTTP Range."
    )
    retryable = True


class RateLimitedError(VidpipeError):
    code = "RATE_LIMITED"
    user_message = "The server is rate limiting us (HTTP 429/403)."
    remediation = "Switch to `--preset safe` and retry in a few minutes."
    retryable = True


class MuxError(VidpipeError):
    code = "MUX_FAILED"
    user_message = "Video and audio could not be combined into one file."
    remediation = (
        "Intermediates were kept - retry with `--container mkv` or allow "
        "re-encoding with `--allow-reencode`."
    )
    retryable = True


class SilentFileError(VidpipeError):
    """The dominant novice failure. We fail loudly instead of delivering it."""

    code = "SILENT_FILE_BLOCKED"
    user_message = "The finished file had no audio track, so it was not delivered."
    remediation = (
        "Intermediates were kept for a one-click retry. `--no-strict-av` "
        "delivers video-only output on purpose (not recommended)."
    )
    retryable = True


class ToolMissingError(VidpipeError):
    code = "TOOL_MISSING"
    user_message = "A required external tool is missing."
    remediation = "Run `vidpipe doctor` for install instructions."


class UpdateError(VidpipeError):
    code = "UPDATE_FAILED"
    user_message = "The yt-dlp update did not complete."
    remediation = "The previous version is still active; downloads keep working."
    retryable = True


class SnifferUnavailableError(VidpipeError):
    code = "SNIFFER_UNAVAILABLE"
    user_message = "Browser capture (Level 3) is not available."
    remediation = (
        "Recommended: load the bundled `browser-extension` folder in Chrome "
        "(chrome://extensions -> Developer mode -> Load unpacked), pair it with "
        "the code shown in the Vidpipe window, then capture from the video tab. "
        "The Playwright fallback is optional: run `install-browser-capture.bat`."
    )


class JobCancelled(VidpipeError):
    code = "CANCELLED"
    user_message = "Job cancelled."
    remediation = "Start it again whenever you want."
    retryable = True


class ConfigError(VidpipeError):
    code = "CONFIG_INVALID"
    user_message = "A setting is invalid."
    remediation = "Run `vidpipe config show` to inspect the current values."


HARD_STOP_CODES = {DrmProtectedError.code, PaywallError.code, JobCancelled.code}
