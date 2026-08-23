"""DRM / paywall detection. This module only ever says "stop".

Two requirements pull in opposite directions:
  1. Abort on Widevine / PlayReady / FairPlay / cenc signals (hard boundary).
  2. Keep false-positive aborts under 2% (a blog post *about* Widevine must
     not block a download).

So detection is context-aware instead of a naive substring scan: markers only
count inside an EXT-X-KEY line, a DASH ContentProtection element, an EME call,
or a DRM-shaped JSON key. Nothing here decrypts, strips or works around a
protection measure - it classifies and stops.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .errors import DrmProtectedError, PaywallError

# Well-known DRM system IDs (ISO/IEC 23001-7 registry).
SYSTEM_IDS: Dict[str, str] = {
    "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed": "Widevine",
    "9a04f079-9840-4286-ab92-e65be0885f95": "PlayReady",
    "94ce86fb-07ff-4f43-adb8-93d2fa968ca2": "FairPlay",
    "1077efec-c0b2-4d02-ace3-3c1e52e2fb4b": "ClearKey",
    "5e629af5-38da-4063-8977-97ffbd9902d4": "Marlin",
    "f239e769-efa3-4850-9c16-a903c6932efb": "Adobe Primetime",
    "adb41c24-2dbf-4a6d-958b-4457c0d27b95": "Nagra",
}

KEY_SYSTEM_MARKERS: Dict[str, str] = {
    "com.widevine.alpha": "Widevine",
    "com.microsoft.playready": "PlayReady",
    "com.apple.fps": "FairPlay",
    "com.apple.streamingkeydelivery": "FairPlay",
    "org.w3.clearkey": "ClearKey",
    "com.nagra.prm": "Nagra",
}

# Used by the Level 3 sniffer to abort on licence traffic.
#
# Split into strong and weak evidence on purpose. A false positive here is not
# harmless: server._submit_extension_job turns ONE matching candidate URL into a
# 403 DRM_PROTECTED for the *whole* capture, so an over-broad pattern silently
# kills legitimate jobs. Strong markers name a DRM system or licence endpoint
# outright. A bare `/license` path segment is weak: ordinary content lives under
# paths like /license/, /licenses/ and /licensed-content/.
LICENSE_STRONG_PATTERNS = [
    r"\bwidevine\b",
    r"\bplayready\b",
    r"\bfairplay\b",
    r"licen[cs]e[-_.]?(server|proxy|acquisition)",
    r"getlicen[cs]e",
    r"acquirelicen[cs]e",
    r"drm[-_/]?(proxy|token|gateway)",
    r"/wv(/|_)",
    r"/fps(/|_)",
    r"\bkeyos\b",
    r"\baxinom\b",
    r"\bezdrm\b",
]

# `(?![a-z0-9-])` keeps `/licensed-content/` and `/licenses/` out: only a whole
# `/license` or `/licence` path segment counts.
LICENSE_WEAK_PATTERNS = [r"/licen[cs]e(?![a-z0-9-])"]

# Kept for backwards compatibility with anything importing the old name.
LICENSE_URL_PATTERNS = LICENSE_STRONG_PATTERNS + LICENSE_WEAK_PATTERNS

_LICENSE_STRONG_RE = re.compile("|".join(LICENSE_STRONG_PATTERNS), re.IGNORECASE)
_LICENSE_WEAK_RE = re.compile("|".join(LICENSE_WEAK_PATTERNS), re.IGNORECASE)
_LICENSE_RE = re.compile("|".join(LICENSE_URL_PATTERNS), re.IGNORECASE)

# A licence endpoint does not serve segments, playlists, images or scripts.
_MEDIA_ASSET_RE = re.compile(
    r"\.(m3u8|mpd|mp4|m4s|m4a|m4v|ts|webm|mkv|mov|aac|mp3|ogg|opus|flac|wav"
    r"|vtt|srt|ass|jpg|jpeg|png|gif|webp|svg|css|js|woff2?)$",
    re.IGNORECASE,
)

PAYWALL_MARKERS = [
    "subscription required",
    "subscribers only",
    "subscriber only",
    "premium only",
    "members only",
    "paywall",
    "log in to watch",
    "sign in to watch",
    "rent or buy",
    "purchase required",
    "\u043f\u043e\u0434\u043f\u0438\u0441\u043a\u0430 \u0442\u0440\u0435\u0431\u0443\u0435\u0442\u0441\u044f",
    "\u0442\u043e\u043b\u044c\u043a\u043e \u0434\u043b\u044f \u043f\u043e\u0434\u043f\u0438\u0441\u0447\u0438\u043a\u043e\u0432",
]

# yt-dlp availability values that mean "we are not entitled to this".
BLOCKED_AVAILABILITY = {
    "needs_auth",
    "premium_only",
    "subscriber_only",
    "private",
}

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
_EME_RE = re.compile(
    r"requestMediaKeySystemAccess\s*\(\s*[\"']([^\"']+)[\"']", re.IGNORECASE
)
_JSON_KEY_RE = re.compile(
    r"[\"'](?:keySystem|key_system|licenseUrl|license_url|licenseServer|drmToday|widevine|playready|fairplay)[\"']\s*:",
    re.IGNORECASE,
)
_CONTENT_PROTECTION_RE = re.compile(r"<ContentProtection\b[^>]*>", re.IGNORECASE)

CLEAR = "clear"
AES128 = "aes128"   # plain HLS AES-128 with a fetchable key: not a DRM system
DRM = "drm"
PAYWALL = "paywall"


@dataclass
class Verdict:
    kind: str = CLEAR
    system: Optional[str] = None
    source: str = ""
    evidence: List[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.kind in (DRM, PAYWALL)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "system": self.system,
            "source": self.source,
            "evidence": self.evidence[:6],
        }

    def raise_if_blocked(self) -> "Verdict":
        if self.kind == DRM:
            raise DrmProtectedError(
                f"{self.system or 'DRM'} signalled in {self.source}",
                user_message=(
                    f"{self.system or 'DRM'} protection detected - this stream "
                    "cannot be downloaded."
                ),
                evidence=self.to_dict(),
            )
        if self.kind == PAYWALL:
            raise PaywallError(
                f"paywall signalled in {self.source}", evidence=self.to_dict()
            )
        return self


def _system_from_text(text: str) -> Optional[str]:
    lowered = text.lower()
    for marker, system in KEY_SYSTEM_MARKERS.items():
        if marker in lowered:
            return system
    for match in _UUID_RE.findall(text):
        system = SYSTEM_IDS.get(match.lower())
        if system:
            return system
    return None


def parse_attributes(line: str) -> Dict[str, str]:
    """Parse `KEY=VALUE,KEY="quoted,value"` attribute lists (HLS style)."""
    attrs: Dict[str, str] = {}
    token = ""
    quoted = False
    parts: List[str] = []
    for char in line:
        if char == '"':
            quoted = not quoted
            token += char
        elif char == "," and not quoted:
            parts.append(token)
            token = ""
        else:
            token += char
    if token:
        parts.append(token)
    for part in parts:
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        attrs[key.strip().upper()] = value.strip().strip('"')
    return attrs


def classify_hls(text: str, source: str = "HLS manifest") -> Verdict:
    """EXT-X-KEY / EXT-X-SESSION-KEY analysis."""
    evidence: List[str] = []
    kind = CLEAR
    system: Optional[str] = None
    for raw in text.splitlines():
        line = raw.strip()
        if not (line.startswith("#EXT-X-KEY") or line.startswith("#EXT-X-SESSION-KEY")):
            continue
        attrs = parse_attributes(line.split(":", 1)[1] if ":" in line else "")
        method = (attrs.get("METHOD") or "").upper()
        keyformat = attrs.get("KEYFORMAT", "identity")
        uri = attrs.get("URI", "")
        if method in ("", "NONE"):
            continue
        detected = _system_from_text(f"{keyformat} {uri}")
        if detected or uri.lower().startswith("skd:") or method.startswith("SAMPLE-AES"):
            kind = DRM
            system = detected or ("FairPlay" if uri.lower().startswith("skd:") else "SAMPLE-AES DRM")
            evidence.append(line[:200])
            break
        if method == "AES-128" and keyformat.lower() in ("identity", ""):
            # Standard HLS AES-128. ffmpeg/yt-dlp handle the published key;
            # this is transport encryption, not a DRM system.
            kind = AES128
            evidence.append(line[:200])
    return Verdict(kind=kind, system=system, source=source, evidence=evidence)


def classify_dash(text: str, source: str = "DASH manifest") -> Verdict:
    evidence: List[str] = []
    system: Optional[str] = None
    for element in _CONTENT_PROTECTION_RE.findall(text):
        evidence.append(element[:200])
        detected = _system_from_text(element)
        if detected:
            system = detected
            break
        if "mp4protection" in element.lower() and "cenc" in element.lower():
            system = system or "cenc (common encryption)"
    if evidence:
        return Verdict(kind=DRM, system=system or "unknown DRM", source=source, evidence=evidence)
    return Verdict(source=source)


def classify_page(html: str, source: str = "page HTML") -> Verdict:
    """Context-aware page scan: EME calls and DRM-shaped JSON keys only."""
    evidence: List[str] = []
    system: Optional[str] = None
    for match in _EME_RE.finditer(html):
        system = KEY_SYSTEM_MARKERS.get(match.group(1).lower(), match.group(1))
        evidence.append(match.group(0)[:200])
    if not evidence:
        for match in _JSON_KEY_RE.finditer(html):
            window = html[match.start() : match.start() + 400]
            detected = _system_from_text(window)
            if detected:
                system = detected
                evidence.append(window[:200])
                break
    if evidence:
        return Verdict(kind=DRM, system=system, source=source, evidence=evidence)
    return Verdict(source=source)


def _url_path(url: str) -> str:
    """Path component only, so a query string cannot fake a file extension."""
    without_scheme = re.sub(r"^[a-z][a-z0-9+.-]*://", "", url or "", flags=re.IGNORECASE)
    return without_scheme.split("#", 1)[0].split("?", 1)[0]


def is_license_url(url: str) -> bool:
    """True when a URL looks like DRM licence acquisition.

    Level 3 aborts on licence traffic, so a false positive kills a legitimate
    capture with a DRM message. Two guards keep it precise:

    * a named DRM system or licence endpoint (strong) always matches;
    * a bare ``/license`` segment (weak) matches only when the URL does not
      plainly address a media, manifest or static asset file - a licence server
      does not hand out ``.m3u8`` or ``.mp4``.

    This narrows false positives without weakening real detection: genuinely
    protected streams are still caught in the manifest by :func:`classify_hls`
    and :func:`classify_dash`, which are the authoritative checks.
    """
    target = url or ""
    if not target:
        return False
    if _LICENSE_STRONG_RE.search(target):
        return True
    if _LICENSE_WEAK_RE.search(target):
        return not _MEDIA_ASSET_RE.search(_url_path(target))
    return False


def classify_response(status: int, text: str = "", source: str = "HTTP response") -> Verdict:
    """Entitlement lives in the HTTP status, never in page prose.

    The documented asymmetry (README, ARCHITECTURE section 6, POLICY.md, and the
    CHANGELOG known-limitations list): "members only" in a footer is NOT
    evidence, because otherwise any footer, cookie banner, navigation link or
    article *about* paywalls would kill a legitimate job. Only 401/402, or a 403
    corroborated by a subscription marker, blocks.

    Until 0.12.1 the final branch returned PAYWALL for prose at any status,
    including HTTP 200. Because AUTH_REQUIRED is in HARD_STOP_CODES, one stray
    phrase on a perfectly readable page aborted the whole job with no fallback.
    Markers on a readable response are now returned as evidence on a CLEAR
    verdict so `vidpipe why` can show what was seen and deliberately ignored.
    """
    lowered = (text or "").lower()
    hits = [marker for marker in PAYWALL_MARKERS if marker in lowered]
    if status in (401, 402) or (status == 403 and hits):
        return Verdict(kind=PAYWALL, source=source, evidence=hits or [f"HTTP {status}"])
    if hits:
        return Verdict(
            kind=CLEAR,
            source=source,
            evidence=[f"ignored paywall prose on HTTP {status}: {hit}" for hit in hits[:3]],
        )
    return Verdict(source=source)


def classify_ytdlp_info(info: Dict[str, Any]) -> Verdict:
    """Read yt-dlp's own metadata before a single media byte is fetched."""
    if not isinstance(info, dict):
        return Verdict()
    formats = info.get("formats") or []
    if info.get("_has_drm") or info.get("has_drm"):
        return Verdict(kind=DRM, system="reported by yt-dlp", source="yt-dlp metadata",
                       evidence=["info._has_drm"])
    if formats and all(fmt.get("has_drm") for fmt in formats if isinstance(fmt, dict)):
        return Verdict(kind=DRM, system="reported by yt-dlp", source="yt-dlp formats",
                       evidence=["every format has_drm"])
    availability = (info.get("availability") or "").lower()
    if availability in BLOCKED_AVAILABILITY:
        return Verdict(kind=PAYWALL, source="yt-dlp metadata", evidence=[availability])
    return Verdict(source="yt-dlp metadata")


def classify_ytdlp_stderr(stderr: str) -> Verdict:
    lowered = (stderr or "").lower()
    if "drm" in lowered and ("protected" in lowered or "encrypted" in lowered):
        line = next(
            (item.strip() for item in (stderr or "").splitlines() if "drm" in item.lower()),
            "",
        )
        return Verdict(kind=DRM, system="reported by yt-dlp", source="yt-dlp stderr",
                       evidence=[line[:200]])
    for marker in ("login required", "sign in", "premium", "subscribe to this channel",
                   "members-only", "paid members"):
        if marker in lowered:
            return Verdict(kind=PAYWALL, source="yt-dlp stderr", evidence=[marker])
    return Verdict(source="yt-dlp stderr")


def strongest(*verdicts: Optional[Verdict]) -> Verdict:
    order = {CLEAR: 0, AES128: 1, PAYWALL: 2, DRM: 3}
    best = Verdict()
    for verdict in verdicts:
        if verdict and order.get(verdict.kind, 0) > order.get(best.kind, 0):
            best = verdict
    return best
