"""HLS and DASH manifest parsing. Pure functions, no network, no site code.

Deliberate scope limit: this understands *formats* (RFC 8216, MPEG-DASH), not
sites. There is no per-host branch anywhere in this file and `tools/lint_no_extractors.py`
fails the build if one appears - that is the "no custom extractors" constraint
turned into an executable rule instead of a promise.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urljoin, urlsplit

from .drm import AES128, classify_dash, classify_hls, parse_attributes
from .errors import (
    HARD_STOP_CODES, EncryptedStreamError, ManifestError, VidpipeError,
)

HLS = "hls"
DASH = "dash"
PROGRESSIVE = "progressive"

MEDIA_EXTENSIONS = {
    ".mp4": "mp4", ".m4v": "mp4", ".m4a": "m4a", ".webm": "webm", ".mkv": "mkv",
    ".mov": "mov", ".ts": "ts", ".m4s": "m4s", ".aac": "aac", ".mp3": "mp3",
    ".opus": "opus", ".flac": "flac", ".ogg": "ogg", ".wav": "wav",
}
SUBTITLE_EXTENSIONS = {".vtt": "webvtt", ".srt": "subrip", ".ass": "ass", ".ttml": "ttml", ".dfxp": "ttml"}


def absolute_url(base: str, ref: str) -> str:
    ref = (ref or "").strip()
    if not ref:
        return base
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", ref) or ref.startswith("//"):
        return ref if not ref.startswith("//") else urljoin(base, ref)
    return urljoin(base, ref)


def path_ext(url: str) -> str:
    path = urlsplit(url).path.lower()
    match = re.search(r"(\.[a-z0-9]{1,5})$", path)
    return match.group(1) if match else ""


def looks_like_manifest(url: str) -> Optional[str]:
    lowered = url.lower()
    if ".m3u8" in lowered:
        return HLS
    if ".mpd" in lowered:
        return DASH
    if path_ext(url) in MEDIA_EXTENSIONS:
        return PROGRESSIVE
    return None


@dataclass
class Segment:
    url: str
    index: int = 0
    init: bool = False
    duration: float = 0.0
    byte_range: Optional[Tuple[int, int]] = None  # (offset, length)


@dataclass
class Track:
    kind: str                    # video | audio | subtitle
    segments: List[Segment] = field(default_factory=list)
    direct_url: Optional[str] = None
    manifest_url: str = ""
    codec: str = ""
    bandwidth: int = 0
    width: int = 0
    height: int = 0
    language: str = "und"
    name: str = ""
    ext: str = "bin"
    duration: float = 0.0

    @property
    def is_segmented(self) -> bool:
        return bool(self.segments)

    def summary(self) -> Dict[str, Any]:
        return {
            "kind": self.kind, "codec": self.codec or None, "height": self.height or None,
            "bandwidth": self.bandwidth or None, "language": self.language,
            "segments": len(self.segments), "direct": bool(self.direct_url), "ext": self.ext,
        }


@dataclass
class MediaSet:
    kind: str
    video: Optional[Track] = None
    audio: Optional[Track] = None
    subtitles: List[Track] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)
    duration: float = 0.0
    audio_declared: bool = False

    @property
    def expects_audio(self) -> bool:
        """True when silence in the output would be a bug, not the source.

        `audio_declared` is the important one: if the manifest advertised an
        audio rendition we could not fetch, the job must fail loudly instead of
        delivering a silent file.
        """
        if self.audio is not None or self.audio_declared:
            return True
        return self.kind == PROGRESSIVE

    def summary(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "video": self.video.summary() if self.video else None,
            "audio": self.audio.summary() if self.audio else None,
            "subtitles": [track.summary() for track in self.subtitles],
            "duration": round(self.duration, 2) or None,
            "evidence": self.evidence,
        }



def _reject_encrypted(verdict) -> None:
    """AES-128 HLS is legal to fetch but we cannot decrypt it here.

    Concatenating encrypted segments would hand the user a file full of noise,
    which is worse than a clear failure. yt-dlp (Level 1) handles AES-128
    natively, so the honest move is to say so and stop.
    """
    verdict.raise_if_blocked()
    if verdict.kind == AES128:
        # Its own code, not MANIFEST_UNSUPPORTED and not NO_MEDIA_FOUND: the
        # stream is fine, this parser just cannot decrypt it. Level 1 can.
        raise EncryptedStreamError(f"AES-128 encrypted HLS ({verdict.source})")

# --------------------------------------------------------------------------
# HLS
# --------------------------------------------------------------------------
def is_master_playlist(text: str) -> bool:
    return "#EXT-X-STREAM-INF" in text


@dataclass
class Variant:
    url: str
    bandwidth: int = 0
    width: int = 0
    height: int = 0
    codecs: str = ""
    audio_group: str = ""
    subtitle_group: str = ""


@dataclass
class Rendition:
    url: str
    group_id: str = ""
    language: str = "und"
    name: str = ""
    default: bool = False
    kind: str = "audio"


def parse_master(text: str, base_url: str) -> Dict[str, Any]:
    variants: List[Variant] = []
    audio: List[Rendition] = []
    subtitles: List[Rendition] = []
    lines = [line.strip() for line in text.splitlines()]
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            uri = ""
            for candidate in lines[index + 1 :]:
                if candidate and not candidate.startswith("#"):
                    uri = candidate
                    break
            if not uri:
                continue
            resolution = attrs.get("RESOLUTION", "")
            width = height = 0
            if "x" in resolution:
                try:
                    width, height = (int(part) for part in resolution.lower().split("x", 1))
                except ValueError:
                    width = height = 0
            variants.append(
                Variant(
                    url=absolute_url(base_url, uri),
                    bandwidth=int(attrs.get("BANDWIDTH") or attrs.get("AVERAGE-BANDWIDTH") or 0),
                    width=width, height=height,
                    codecs=attrs.get("CODECS", ""),
                    audio_group=attrs.get("AUDIO", ""),
                    subtitle_group=attrs.get("SUBTITLES", ""),
                )
            )
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            media_type = (attrs.get("TYPE") or "").upper()
            uri = attrs.get("URI", "")
            rendition = Rendition(
                url=absolute_url(base_url, uri) if uri else "",
                group_id=attrs.get("GROUP-ID", ""),
                language=attrs.get("LANGUAGE", "und"),
                name=attrs.get("NAME", ""),
                default=(attrs.get("DEFAULT", "NO").upper() == "YES"),
                kind="audio" if media_type == "AUDIO" else "subtitle",
            )
            if media_type == "AUDIO":
                audio.append(rendition)
            elif media_type == "SUBTITLES":
                subtitles.append(rendition)
    return {"variants": variants, "audio": audio, "subtitles": subtitles}


def parse_media_playlist(text: str, base_url: str) -> Dict[str, Any]:
    segments: List[Segment] = []
    init: Optional[Segment] = None
    duration_total = 0.0
    pending_duration = 0.0
    pending_range: Optional[Tuple[int, int]] = None
    byte_cursor = 0
    index = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            value = line.split(":", 1)[1].split(",")[0]
            try:
                pending_duration = float(value)
            except ValueError:
                pending_duration = 0.0
        elif line.startswith("#EXT-X-BYTERANGE:"):
            spec = line.split(":", 1)[1]
            length_str, _, offset_str = spec.partition("@")
            try:
                length = int(length_str)
                offset = int(offset_str) if offset_str else byte_cursor
                pending_range = (offset, length)
                byte_cursor = offset + length
            except ValueError:
                pending_range = None
        elif line.startswith("#EXT-X-MAP:"):
            attrs = parse_attributes(line.split(":", 1)[1])
            uri = attrs.get("URI", "")
            if uri:
                init = Segment(url=absolute_url(base_url, uri), index=-1, init=True)
        elif not line.startswith("#"):
            segments.append(
                Segment(
                    url=absolute_url(base_url, line),
                    index=index,
                    duration=pending_duration,
                    byte_range=pending_range,
                )
            )
            duration_total += pending_duration
            index += 1
            pending_duration = 0.0
            pending_range = None
    return {"segments": segments, "init": init, "duration": duration_total}


def select_variant(variants: Sequence[Variant], max_height: Optional[int]) -> Optional[Variant]:
    if not variants:
        return None
    usable = list(variants)
    if max_height:
        capped = [item for item in usable if item.height and item.height <= max_height]
        if capped:
            usable = capped
    return max(usable, key=lambda item: (item.height, item.bandwidth))


def _track_from_playlist(
    kind: str, url: str, text: str, *, codec: str = "", language: str = "und",
    height: int = 0, width: int = 0, bandwidth: int = 0, name: str = "",
) -> Track:
    parsed = parse_media_playlist(text, url)
    segments: List[Segment] = []
    if parsed["init"]:
        segments.append(parsed["init"])
    segments.extend(parsed["segments"])
    if not segments:
        raise ManifestError(f"playlist {url} contained no segments")
    ext = path_ext(segments[-1].url).lstrip(".") or ("vtt" if kind == "subtitle" else "ts")
    return Track(
        kind=kind, segments=segments, manifest_url=url, codec=codec, language=language,
        height=height, width=width, bandwidth=bandwidth, name=name,
        ext=ext, duration=parsed["duration"],
    )


def resolve_hls(
    url: str,
    text: str,
    fetch_text: Callable[[str], str],
    *,
    max_height: Optional[int] = None,
    languages: Sequence[str] = (),
    want_subtitles: bool = True,
    audio_only: bool = False,
) -> MediaSet:
    """Resolve a master or media playlist into a MediaSet. DRM aborts here."""
    _reject_encrypted(classify_hls(text, source=f"HLS manifest {url}"))
    if not is_master_playlist(text):
        track = _track_from_playlist("audio" if audio_only else "video", url, text)
        return MediaSet(kind=HLS, video=None if audio_only else track,
                        audio=track if audio_only else None,
                        evidence={"manifest": "media playlist"}, duration=track.duration)

    master = parse_master(text, url)
    variant = select_variant(master["variants"], max_height)
    if variant is None:
        raise ManifestError("master playlist had no usable variant")
    variant_text = fetch_text(variant.url)
    _reject_encrypted(classify_hls(variant_text, source=f"HLS media playlist {variant.url}"))
    video = _track_from_playlist(
        "video", variant.url, variant_text, codec=variant.codecs,
        height=variant.height, width=variant.width, bandwidth=variant.bandwidth,
    )

    audio_track: Optional[Track] = None
    candidates = [item for item in master["audio"] if item.url]
    if variant.audio_group:
        grouped = [item for item in candidates if item.group_id == variant.audio_group]
        candidates = grouped or candidates
    audio_declared = bool(candidates)
    if candidates:
        chosen = _pick_by_language(candidates, languages)
        audio_text = None
        try:
            audio_text = fetch_text(chosen.url)
        except VidpipeError as exc:
            if exc.code in HARD_STOP_CODES:
                raise
        except OSError:
            pass
        if audio_text is not None:
            _reject_encrypted(classify_hls(audio_text, source=f"HLS audio playlist {chosen.url}"))
            audio_track = _track_from_playlist(
                "audio", chosen.url, audio_text, language=chosen.language, name=chosen.name
            )

    subtitle_tracks: List[Track] = []
    if want_subtitles:
        subs = [item for item in master["subtitles"] if item.url]
        if variant.subtitle_group:
            grouped = [item for item in subs if item.group_id == variant.subtitle_group]
            subs = grouped or subs
        wanted = _filter_languages(subs, languages)
        for rendition in wanted:
            try:
                sub_text = fetch_text(rendition.url)
                subtitle_tracks.append(
                    _track_from_playlist(
                        "subtitle", rendition.url, sub_text,
                        language=rendition.language, name=rendition.name,
                    )
                )
            except (ManifestError, OSError):
                continue  # a missing subtitle must never fail the job

    if audio_only and audio_track is not None:
        return MediaSet(kind=HLS, video=None, audio=audio_track, subtitles=subtitle_tracks,
                        evidence={"manifest": "master playlist", "variant": variant.url},
                        duration=audio_track.duration)
    return MediaSet(
        kind=HLS, video=video, audio=audio_track, subtitles=subtitle_tracks,
        evidence={
            "manifest": "master playlist", "variant": variant.url,
            "variants_seen": len(master["variants"]),
            "separate_audio": audio_track is not None,
            "audio_declared": audio_declared,
        },
        duration=video.duration,
        audio_declared=audio_declared,
    )


def _pick_by_language(items: Sequence[Rendition], languages: Sequence[str]) -> Rendition:
    for wanted in languages:
        for item in items:
            if item.language.lower().startswith(wanted.lower()):
                return item
    for item in items:
        if item.default:
            return item
    return items[0]


def _filter_languages(items: Sequence[Rendition], languages: Sequence[str]) -> List[Rendition]:
    if not languages:
        return list(items)
    picked = [
        item for item in items
        if any(item.language.lower().startswith(lang.lower()) for lang in languages)
    ]
    return picked or [item for item in items if item.default][:1]


# --------------------------------------------------------------------------
# DASH
# --------------------------------------------------------------------------
_DURATION_RE = re.compile(
    r"P(?:(?P<days>[\d.]+)D)?T?(?:(?P<hours>[\d.]+)H)?(?:(?P<minutes>[\d.]+)M)?(?:(?P<seconds>[\d.]+)S)?"
)


def parse_iso_duration(value: Optional[str]) -> float:
    if not value:
        return 0.0
    match = _DURATION_RE.match(value.strip())
    if not match:
        return 0.0
    parts = {key: float(val) for key, val in match.groupdict().items() if val}
    return (
        parts.get("days", 0) * 86400
        + parts.get("hours", 0) * 3600
        + parts.get("minutes", 0) * 60
        + parts.get("seconds", 0)
    )


def _tag(element: ET.Element) -> str:
    return element.tag.split("}", 1)[-1]


def _children(element: ET.Element, name: str) -> List[ET.Element]:
    return [child for child in element if _tag(child) == name]


def _base_url(element: ET.Element, current: str) -> str:
    for child in _children(element, "BaseURL"):
        if child.text and child.text.strip():
            current = absolute_url(current, child.text.strip())
    return current


def expand_template(template: str, *, rep_id: str = "", bandwidth: int = 0,
                    number: Optional[int] = None, time: Optional[int] = None) -> str:
    """Expand $RepresentationID$, $Bandwidth$, $Number%0Nd$, $Time$."""
    def replace(match: "re.Match[str]") -> str:
        name = match.group("name")
        fmt = match.group("fmt") or ""
        if name == "RepresentationID":
            return rep_id
        if name == "Bandwidth":
            value: Any = bandwidth
        elif name == "Number":
            value = number if number is not None else 0
        elif name == "Time":
            value = time if time is not None else 0
        else:
            return match.group(0)
        return ("%" + fmt[1:] if fmt else "%d") % value if fmt else str(value)

    result = re.sub(r"\$(?P<name>[A-Za-z]+)(?P<fmt>%0\d+d)?\$", replace, template)
    return result.replace("$$", "$")


def _segments_from_template(
    node: ET.Element, base: str, rep_id: str, bandwidth: int, period_duration: float
) -> Tuple[List[Segment], Optional[Segment]]:
    timescale = float(node.get("timescale") or 1)
    start_number = int(node.get("startNumber") or 1)
    media = node.get("media") or ""
    init_attr = node.get("initialization")
    init_segment = None
    if init_attr:
        init_segment = Segment(
            url=absolute_url(base, expand_template(init_attr, rep_id=rep_id, bandwidth=bandwidth)),
            index=-1, init=True,
        )
    segments: List[Segment] = []
    timelines = _children(node, "SegmentTimeline")
    if timelines:
        current_time = 0
        number = start_number
        for entry in _children(timelines[0], "S"):
            if entry.get("t") is not None:
                current_time = int(entry.get("t") or 0)
            duration = int(entry.get("d") or 0)
            repeat = int(entry.get("r") or 0)
            for _ in range(repeat + 1):
                segments.append(
                    Segment(
                        url=absolute_url(
                            base,
                            expand_template(media, rep_id=rep_id, bandwidth=bandwidth,
                                            number=number, time=current_time),
                        ),
                        index=len(segments),
                        duration=duration / timescale if timescale else 0.0,
                    )
                )
                current_time += duration
                number += 1
        return segments, init_segment

    duration_attr = node.get("duration")
    if not duration_attr or period_duration <= 0:
        raise ManifestError("SegmentTemplate without timeline or duration is unsupported")
    seg_duration = float(duration_attr) / (timescale or 1)
    count = int(math.ceil(period_duration / seg_duration)) if seg_duration > 0 else 0
    for offset in range(count):
        number = start_number + offset
        segments.append(
            Segment(
                url=absolute_url(
                    base,
                    expand_template(media, rep_id=rep_id, bandwidth=bandwidth, number=number),
                ),
                index=offset, duration=seg_duration,
            )
        )
    return segments, init_segment


def _segments_from_list(node: ET.Element, base: str) -> Tuple[List[Segment], Optional[Segment]]:
    init_segment = None
    for init in _children(node, "Initialization"):
        source = init.get("sourceURL")
        if source:
            init_segment = Segment(url=absolute_url(base, source), index=-1, init=True)
    segments = []
    for index, item in enumerate(_children(node, "SegmentURL")):
        media = item.get("media")
        if media:
            segments.append(Segment(url=absolute_url(base, media), index=index))
    return segments, init_segment


def resolve_dash(
    url: str,
    text: str,
    *,
    max_height: Optional[int] = None,
    languages: Sequence[str] = (),
    want_subtitles: bool = True,
    audio_only: bool = False,
) -> MediaSet:
    classify_dash(text, source=f"DASH manifest {url}").raise_if_blocked()
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ManifestError(f"invalid MPD: {exc}") from exc

    mpd_duration = parse_iso_duration(root.get("mediaPresentationDuration"))
    mpd_base = _base_url(root, url)
    best: Dict[str, Optional[Track]] = {"video": None, "audio": None}
    subtitle_tracks: List[Track] = []

    for period in _children(root, "Period"):
        period_base = _base_url(period, mpd_base)
        period_duration = parse_iso_duration(period.get("duration")) or mpd_duration
        for adaptation in _children(period, "AdaptationSet"):
            set_base = _base_url(adaptation, period_base)
            mime = (adaptation.get("mimeType") or "").lower()
            content_type = (adaptation.get("contentType") or "").lower()
            language = adaptation.get("lang") or "und"
            kind = content_type or mime.split("/")[0]
            if kind not in ("video", "audio", "text", "application"):
                continue
            for representation in _children(adaptation, "Representation"):
                rep_base = _base_url(representation, set_base)
                rep_id = representation.get("id") or ""
                bandwidth = int(representation.get("bandwidth") or 0)
                height = int(representation.get("height") or adaptation.get("maxHeight") or 0)
                width = int(representation.get("width") or 0)
                codec = representation.get("codecs") or adaptation.get("codecs") or ""
                templates = _children(representation, "SegmentTemplate") or _children(adaptation, "SegmentTemplate")
                lists = _children(representation, "SegmentList") or _children(adaptation, "SegmentList")
                segments: List[Segment] = []
                init_segment: Optional[Segment] = None
                direct: Optional[str] = None
                if templates:
                    segments, init_segment = _segments_from_template(
                        templates[0], rep_base, rep_id, bandwidth, period_duration
                    )
                elif lists:
                    segments, init_segment = _segments_from_list(lists[0], rep_base)
                else:
                    direct = rep_base if rep_base != url else None
                    if direct is None:
                        continue
                ordered: List[Segment] = ([init_segment] if init_segment else []) + segments
                track_kind = "subtitle" if kind in ("text", "application") else kind
                ext = path_ext(ordered[-1].url).lstrip(".") if ordered else path_ext(direct or "").lstrip(".")
                track = Track(
                    kind=track_kind, segments=ordered, direct_url=direct, manifest_url=url,
                    codec=codec, bandwidth=bandwidth, height=height, width=width,
                    language=language, ext=ext or ("m4s" if ordered else "mp4"),
                    duration=period_duration,
                )
                if track_kind == "subtitle":
                    if want_subtitles:
                        subtitle_tracks.append(track)
                    continue
                if track_kind == "video" and max_height and height and height > max_height:
                    continue
                current = best.get(track_kind)
                score = (track.height, track.bandwidth)
                if current is None or score > (current.height, current.bandwidth):
                    best[track_kind] = track

    if languages and subtitle_tracks:
        filtered = [
            track for track in subtitle_tracks
            if any(track.language.lower().startswith(lang.lower()) for lang in languages)
        ]
        subtitle_tracks = filtered or subtitle_tracks[:1]

    video = None if audio_only else best["video"]
    audio = best["audio"]
    if video is None and audio is None:
        raise ManifestError("MPD contained no usable audio or video representation")
    return MediaSet(
        kind=DASH, video=video, audio=audio, subtitles=subtitle_tracks,
        evidence={"separate_audio": audio is not None, "periods": len(_children(root, "Period"))},
        duration=mpd_duration,
    )


def progressive_set(url: str, ext: Optional[str] = None) -> MediaSet:
    extension = (ext or path_ext(url).lstrip(".") or "mp4").lower()
    track = Track(kind="video", direct_url=url, ext=extension, manifest_url=url)
    return MediaSet(kind=PROGRESSIVE, video=track, evidence={"direct": True})
