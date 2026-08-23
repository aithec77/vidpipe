"""Level 2: generic signal probe. Format knowledge only, never site knowledge.

Every candidate URL is attributed to the *signal* that produced it and that
attribution is written to telemetry (`level2_signal`). That is the whole point:
Level 2 lives in Cynefin's Complex domain, so the only honest way to improve it
is to measure which signals actually pay off instead of guessing.

The hard rule: signals are format-level (`<video>`, `.m3u8`, `.mpd`, JSON-LD,
OpenGraph, generic JSON media keys). No hostname ever appears in a branch.
"""

from __future__ import annotations

import html
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .. import drm
from ..errors import HARD_STOP_CODES, ManifestError, NoMediaFoundError, VidpipeError
from ..manifest import (
    DASH, HLS, MediaSet, PROGRESSIVE, absolute_url, looks_like_manifest,
    path_ext, progressive_set, resolve_dash, resolve_hls,
)
from .base import LevelContext, LevelOutcome, safe_filename

SIGNALS = (
    "direct_url", "video_tag", "source_tag", "m3u8_in_html", "mpd_in_html",
    "json_ld", "open_graph", "json_media_key",
)

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_OG_TITLE_RE = re.compile(r"<meta[^>]+property=[\"']og:title[\"'][^>]+content=[\"'](.*?)[\"']", re.I)
_VIDEO_TAG_RE = re.compile(r"<video\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.I)
_SOURCE_TAG_RE = re.compile(r"<source\b[^>]*\bsrc=[\"']([^\"']+)[\"']", re.I)
_M3U8_RE = re.compile(r"[\"'(]([^\"'()\s\\]+\.m3u8[^\"'()\s\\]*)", re.I)
_MPD_RE = re.compile(r"[\"'(]([^\"'()\s\\]+\.mpd[^\"'()\s\\]*)", re.I)
_JSON_LD_RE = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.I | re.S
)
_META_RE = re.compile(r"<meta\b([^>]+)>", re.I)
_ATTR_RE = re.compile(r"([a-zA-Z:_-]+)\s*=\s*[\"']([^\"']*)[\"']")
_JSON_KEY_RE = re.compile(
    r"[\"'](?:file|url|src|source|hls|dash|manifest|playlist|stream|streamUrl|videoUrl|contentUrl)"
    r"[\"']\s*:\s*[\"']([^\"']{8,600})[\"']",
    re.I,
)
OG_KEYS = (
    "og:video:secure_url", "og:video:url", "og:video",
    "twitter:player:stream", "video:secure_url",  # noqa: sites - standard meta name, not per-site logic
)


def unescape_url(value: str) -> str:
    text = html.unescape(value or "").strip()
    text = text.replace("\\/", "/").replace("\\u002F", "/").replace("\\u0026", "&")
    return text.strip().strip("'\"")


@dataclass(frozen=True)
class Candidate:
    url: str
    signal: str
    kind: str  # hls | dash | progressive

    def score(self) -> Tuple[int, int]:
        kind_rank = {HLS: 3, DASH: 3, PROGRESSIVE: 2}.get(self.kind, 1)
        signal_rank = len(SIGNALS) - SIGNALS.index(self.signal) if self.signal in SIGNALS else 0
        return (kind_rank, signal_rank)


def extract_title(page_html: str) -> str:
    match = _OG_TITLE_RE.search(page_html) or _TITLE_RE.search(page_html)
    return html.unescape(match.group(1)).strip() if match else ""


def _iter_json_ld(page_html: str) -> Iterable[Any]:
    for block in _JSON_LD_RE.findall(page_html):
        try:
            yield json.loads(block.strip())
        except json.JSONDecodeError:
            continue


def _walk(node: Any) -> Iterable[Dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _meta_map(page_html: str) -> Dict[str, str]:
    found: Dict[str, str] = {}
    for raw in _META_RE.findall(page_html):
        attrs = {key.lower(): value for key, value in _ATTR_RE.findall(raw)}
        name = attrs.get("property") or attrs.get("name")
        content = attrs.get("content")
        if name and content:
            found.setdefault(name.lower(), content)
    return found


def classify_candidate(url: str) -> Optional[str]:
    return looks_like_manifest(url)


def collect_candidates(page_url: str, page_html: str) -> List[Candidate]:
    """Ordered, de-duplicated candidates with the signal that found them."""
    found: List[Candidate] = []
    seen: set[str] = set()

    def add(raw: str, signal: str) -> None:
        url = absolute_url(page_url, unescape_url(raw))
        if not url or url in seen or not url.lower().startswith(("http://", "https://")):
            return
        kind = classify_candidate(url)
        if kind is None:
            return
        seen.add(url)
        found.append(Candidate(url=url, signal=signal, kind=kind))

    for raw in _VIDEO_TAG_RE.findall(page_html):
        add(raw, "video_tag")
    for raw in _SOURCE_TAG_RE.findall(page_html):
        add(raw, "source_tag")
    for raw in _M3U8_RE.findall(page_html):
        add(raw, "m3u8_in_html")
    for raw in _MPD_RE.findall(page_html):
        add(raw, "mpd_in_html")
    for document in _iter_json_ld(page_html):
        for node in _walk(document):
            for key in ("contentUrl", "embedUrl", "url"):
                value = node.get(key)
                if isinstance(value, str):
                    add(value, "json_ld")
    metas = _meta_map(page_html)
    for key in OG_KEYS:
        if key in metas:
            add(metas[key], "open_graph")
    for raw in _JSON_KEY_RE.findall(page_html):
        add(raw, "json_media_key")
    return sorted(found, key=lambda item: item.score(), reverse=True)


class Level2Generic:
    level = 2

    def __init__(self, ctx: LevelContext) -> None:
        self.ctx = ctx

    def run(self, url: str, out_dir: Path) -> LevelOutcome:
        started = time.monotonic()
        ctx = self.ctx
        ctx.events.publish("level_start", job=ctx.job_id, level=2, detail="generic signal probe")
        cfg = ctx.cfg
        title = ""
        candidates: List[Candidate] = []
        notes: List[str] = []

        direct_kind = looks_like_manifest(url)
        if direct_kind:
            candidates.append(Candidate(url=url, signal="direct_url", kind=direct_kind))
            ctx.telemetry.event("level2_signal", signal="direct_url", hit=True)
            notes.append("URL is itself a manifest or media file")
        else:
            response = ctx.client.request(url, max_bytes=cfg.pipeline.max_html_bytes)
            page_html = response.text()
            drm.classify_page(page_html, source=f"page {url}").raise_if_blocked()
            drm.classify_response(response.status, page_html, source=f"page {url}").raise_if_blocked()
            title = extract_title(page_html)
            candidates = collect_candidates(url, page_html)
            hits = {candidate.signal for candidate in candidates}
            for signal in SIGNALS:
                if signal == "direct_url":
                    continue
                ctx.telemetry.event("level2_signal", signal=signal, hit=signal in hits)
            notes.append(f"{len(candidates)} candidate(s) from signals: {', '.join(sorted(hits)) or 'none'}")

        if not candidates:
            raise NoMediaFoundError(
                f"no media signal found on {url}",
                user_message="No downloadable media was found in this page's markup.",
                remediation=(
                    "The player probably builds its URLs in JavaScript. "
                    "Enable Level 3 (browser capture) with --allow-sniffer if you want Vidpipe to watch the network."
                ),
            )

        last_error: Optional[Exception] = None
        for candidate in candidates[: cfg.pipeline.max_level2_candidates]:
            if ctx.cancelled():
                break
            try:
                media = self.resolve(candidate, referer=url)
            except VidpipeError as exc:
                if exc.code in HARD_STOP_CODES:
                    raise
                last_error = exc
                notes.append(f"{candidate.signal} -> {exc.code}")
                continue
            except (OSError, ManifestError) as exc:
                last_error = exc
                notes.append(f"{candidate.signal} -> {type(exc).__name__}")
                continue
            ctx.telemetry.event(
                "level2_resolved", signal=candidate.signal, kind=candidate.kind,
                separate_audio=bool(media.audio),
            )
            notes.append(f"resolved via {candidate.signal} ({candidate.kind})")
            return LevelOutcome(
                level=2,
                status="ok",
                media=media,
                title=safe_filename(title or Path(path_ext(candidate.url) or "media").stem or "media"),
                info={"signal": candidate.signal, "kind": candidate.kind, "manifest": candidate.url},
                expects_audio=media.expects_audio,
                subs_available=bool(media.subtitles),
                notes=notes,
                seconds=round(time.monotonic() - started, 3),
            )

        raise NoMediaFoundError(
            f"all {len(candidates)} Level 2 candidates failed: {last_error}",
            user_message="Vidpipe found media links but none of them could be read.",
            remediation="Try Level 3 (browser capture) with --allow-sniffer, or check whether the link needs a login.",
        )

    def resolve(self, candidate: Candidate, referer: str = "") -> MediaSet:
        ctx = self.ctx
        cfg = ctx.cfg
        languages = cfg.subtitles.languages if cfg.subtitles.enabled else ()
        if candidate.kind == HLS:
            text = ctx.client.get_text(candidate.url, referer=referer)
            return resolve_hls(
                candidate.url, text,
                fetch_text=lambda child: ctx.client.get_text(child, referer=referer),
                max_height=cfg.quality_height(), languages=languages,
                want_subtitles=cfg.subtitles.enabled, audio_only=cfg.audio_only(),
            )
        if candidate.kind == DASH:
            text = ctx.client.get_text(candidate.url, referer=referer)
            return resolve_dash(
                candidate.url, text, max_height=cfg.quality_height(), languages=languages,
                want_subtitles=cfg.subtitles.enabled, audio_only=cfg.audio_only(),
            )
        head = ctx.client.head(candidate.url, referer=referer)
        content_type = head.content_type
        if content_type and not content_type.startswith(("video/", "audio/", "application/")):
            raise NoMediaFoundError(f"{candidate.url} returned {content_type}, not media")
        return progressive_set(candidate.url)
