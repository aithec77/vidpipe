"""Throttled HTTP client and the segment worker pool.

Everything network-facing goes through `HttpClient`, which is wrapped by the
rate limiter, so there is exactly one place where aggression can be tuned.
The pool keeps sequential mode available (workers=1) because it is the most
reliable fallback when a host misbehaves.
"""

from __future__ import annotations

import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import NetworkConfig
from .errors import (
    InsufficientStorageError, JobCancelled, PaywallError, RateLimitedError,
    SegmentDownloadError, is_storage_os_error,
)
from .events import EventBus
from .manifest import Segment, Track
from .ratelimit import RateLimiter
from .telemetry import Telemetry

MEDIA_MIME_PREFIXES = ("video/", "audio/", "application/vnd.apple.mpegurl",
                       "application/x-mpegurl", "application/dash+xml",
                       "application/octet-stream", "text/vtt", "application/mp4")


class _RangeResumeRejected(Exception):
    """The origin ignored or changed a requested resume range."""


@dataclass
class Response:
    url: str
    status: int
    headers: Dict[str, str]
    body: bytes = b""

    @property
    def content_type(self) -> str:
        return (self.headers.get("content-type") or "").split(";")[0].strip().lower()

    @property
    def length(self) -> int:
        try:
            return int(self.headers.get("content-length") or 0)
        except ValueError:
            return 0

    def text(self, limit: int = 4_000_000) -> str:
        return self.body[:limit].decode("utf-8", errors="replace")


class HttpClient:
    def __init__(
        self,
        cfg: NetworkConfig,
        limiter: Optional[RateLimiter] = None,
        telemetry: Optional[Telemetry] = None,
    ) -> None:
        self.cfg = cfg
        self.limiter = limiter or RateLimiter(cfg)
        self.telemetry = telemetry

    def _headers(self, extra: Optional[Dict[str, str]] = None, referer: str = "") -> Dict[str, str]:
        headers = {
            "User-Agent": self.cfg.user_agent,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if referer:
            headers["Referer"] = referer
        headers.update(extra or {})
        return headers

    def request(
        self,
        url: str,
        *,
        method: str = "GET",
        headers: Optional[Dict[str, str]] = None,
        referer: str = "",
        max_bytes: Optional[int] = None,
        sink: Optional[Any] = None,
        on_chunk: Optional[Callable[[int], None]] = None,
        cancel: Optional[threading.Event] = None,
        timeout: Optional[float] = None,
        expected_range_start: Optional[int] = None,
    ) -> Response:
        """One throttled request with retries, back-off and 429/403 handling."""
        attempts = self.cfg.retries + 1
        last_error: Optional[Exception] = None
        for attempt in range(1, attempts + 1):
            if cancel is not None and cancel.is_set():
                raise JobCancelled("cancelled before request")
            request = Request(url, method=method, headers=self._headers(headers, referer))
            started = time.monotonic()
            try:
                with self.limiter.slot(url):
                    with urlopen(request, timeout=timeout or self.cfg.read_timeout) as response:
                        status = getattr(response, "status", 200) or 200
                        head = {key.lower(): value for key, value in response.headers.items()}
                        if expected_range_start is not None:
                            content_range = (head.get("content-range") or "").lower()
                            expected_prefix = f"bytes {expected_range_start}-"
                            if status != 206 or not content_range.startswith(expected_prefix):
                                raise _RangeResumeRejected(
                                    f"expected HTTP 206 {expected_prefix}, got {status} {content_range!r}"
                                )
                        first_byte = True
                        body = b""
                        total = 0
                        while True:
                            if cancel is not None and cancel.is_set():
                                raise JobCancelled("cancelled mid-transfer")
                            chunk = response.read(self.cfg.chunk_size)
                            if not chunk:
                                break
                            if first_byte:
                                first_byte = False
                                if self.telemetry:
                                    self.telemetry.event(
                                        "first_byte", seconds=round(time.monotonic() - started, 4),
                                        url=url,
                                    )
                            total += len(chunk)
                            self.limiter.consume_bytes(len(chunk))
                            if on_chunk:
                                on_chunk(len(chunk))
                            if sink is not None:
                                sink.write(chunk)
                            else:
                                body += chunk
                            if max_bytes and total >= max_bytes:
                                break
                        elapsed = max(time.monotonic() - started, 1e-6)
                        if self.telemetry:
                            self.telemetry.event("http_response", status=status, url=url, bytes=total)
                            self.telemetry.event("throughput", bytes=total, seconds=round(elapsed, 4))
                        self.limiter.note_success(url)
                        return Response(url=url, status=status, headers=head, body=body)
            except HTTPError as exc:
                last_error = exc
                head = {key.lower(): value for key, value in (exc.headers or {}).items()}
                if self.telemetry:
                    self.telemetry.event("http_response", status=exc.code, url=url, bytes=0)
                if exc.code in (401, 402):
                    raise PaywallError(f"HTTP {exc.code} for {url}") from exc
                if exc.code in (429, 403, 503):
                    retry_after = head.get("retry-after")
                    try:
                        wait = float(retry_after) if retry_after else 0.0
                    except ValueError:
                        wait = 0.0
                    delay = self.limiter.note_response(url, exc.code, wait or None)
                    if attempt >= attempts:
                        raise RateLimitedError(f"HTTP {exc.code} for {url}") from exc
                    time.sleep(min(delay + random.uniform(0, 0.4), self.cfg.backoff_max))
                    continue
                if exc.code in (404, 410) or attempt >= attempts:
                    raise SegmentDownloadError(f"HTTP {exc.code} for {url}") from exc
            except (URLError, TimeoutError, ConnectionError) as exc:
                last_error = exc
                if attempt >= attempts:
                    raise SegmentDownloadError(f"{type(exc).__name__} for {url}: {exc}") from exc
            except OSError as exc:
                if is_storage_os_error(exc):
                    raise InsufficientStorageError(
                        f"{type(exc).__name__} while writing {url}: {exc}",
                        evidence={"errno": exc.errno},
                    ) from exc
                raise
            delay = self.limiter.backoff_delay(attempt) + random.uniform(0, 0.3)
            if self.telemetry:
                self.telemetry.event("segment_retry", url=url, attempt=attempt, delay=round(delay, 3))
            time.sleep(delay)
        raise SegmentDownloadError(f"exhausted retries for {url}: {last_error}")

    def get_text(self, url: str, referer: str = "", max_bytes: int = 4_000_000) -> str:
        return self.request(url, referer=referer, max_bytes=max_bytes).text()

    def head(self, url: str, referer: str = "") -> Response:
        try:
            return self.request(url, method="HEAD", referer=referer)
        except SegmentDownloadError:
            # Some servers reject HEAD; fall back to a 1-byte ranged GET.
            return self.request(url, referer=referer, headers={"Range": "bytes=0-0"}, max_bytes=1)


@dataclass
class TrackProgress:
    total_segments: int = 0
    done_segments: int = 0
    bytes: int = 0
    retries: int = 0
    started: float = field(default_factory=time.monotonic)

    @property
    def speed(self) -> float:
        elapsed = max(time.monotonic() - self.started, 1e-6)
        return self.bytes / elapsed

    @property
    def eta(self) -> Optional[float]:
        if not self.total_segments or not self.done_segments:
            return None
        elapsed = time.monotonic() - self.started
        per_segment = elapsed / self.done_segments
        return max(0.0, per_segment * (self.total_segments - self.done_segments))


class SegmentPool:
    """Bounded worker pool with per-segment retry and resume."""

    def __init__(
        self,
        cfg: NetworkConfig,
        client: HttpClient,
        events: Optional[EventBus] = None,
        telemetry: Optional[Telemetry] = None,
    ) -> None:
        self.cfg = cfg
        self.client = client
        self.events = events
        self.telemetry = telemetry

    def download_track(
        self,
        track: Track,
        dest_dir: Path,
        *,
        job_id: str = "",
        referer: str = "",
        cancel: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[TrackProgress], None]] = None,
    ) -> Path:
        dest_dir.mkdir(parents=True, exist_ok=True)
        if track.direct_url and not track.segments:
            return self._download_file(
                track.direct_url, dest_dir / f"{track.kind}.{track.ext}",
                referer=referer, cancel=cancel, on_progress=on_progress, job_id=job_id,
            )

        progress = TrackProgress(total_segments=len(track.segments))
        lock = threading.Lock()
        paths: Dict[int, Path] = {}

        def worker(segment: Segment) -> None:
            name = f"{track.kind}_{'init' if segment.init else str(segment.index).zfill(6)}.part"
            target = dest_dir / name
            final = target.with_suffix(".seg")
            if final.exists() and final.stat().st_size > 0:
                with lock:
                    paths[segment.index] = final
                    progress.done_segments += 1
                    progress.bytes += final.stat().st_size
                return
            resume_from = target.stat().st_size if target.exists() else 0
            if segment.byte_range and resume_from > segment.byte_range[1]:
                target.unlink()
                resume_from = 0
            if segment.byte_range and resume_from == segment.byte_range[1]:
                target.replace(final)
                with lock:
                    paths[segment.index] = final
                    progress.done_segments += 1
                    progress.bytes += final.stat().st_size
                return

            def transfer(request_headers: Dict[str, str], mode: str,
                         expected_start: Optional[int]) -> None:
                def note(count: int) -> None:
                    with lock:
                        progress.bytes += count

                with target.open(mode) as sink:
                    self.client.request(
                        segment.url, headers=request_headers, referer=referer, sink=sink,
                        on_chunk=note, cancel=cancel,
                        expected_range_start=expected_start,
                    )

            headers: Dict[str, str] = {}
            expected_start: Optional[int] = None
            if segment.byte_range:
                offset, length = segment.byte_range
                expected_start = offset + resume_from
                headers["Range"] = f"bytes={expected_start}-{offset + length - 1}"
            elif resume_from:
                expected_start = resume_from
                headers["Range"] = f"bytes={resume_from}-"
            try:
                transfer(headers, "ab" if resume_from else "wb", expected_start)
            except _RangeResumeRejected as exc:
                target.unlink(missing_ok=True)
                if segment.byte_range:
                    offset, length = segment.byte_range
                    if resume_from == 0:
                        raise SegmentDownloadError(
                            f"server ignored required byte range for {segment.url}: {exc}"
                        ) from exc
                    try:
                        transfer({"Range": f"bytes={offset}-{offset + length - 1}"},
                                 "wb", offset)
                    except _RangeResumeRejected as retry_exc:
                        raise SegmentDownloadError(
                            f"server ignored required byte range for {segment.url}: {retry_exc}"
                        ) from retry_exc
                else:
                    # The origin ignored a resume Range. Restart safely rather than
                    # appending a second full response to the existing .part file.
                    transfer({}, "wb", None)
            target.replace(final)
            with lock:
                paths[segment.index] = final
                progress.done_segments += 1
            if on_progress:
                on_progress(progress)
            if self.events:
                self.events.publish(
                    "segment_progress", job=job_id, track=track.kind,
                    done=progress.done_segments, total=progress.total_segments,
                    bytes=progress.bytes, speed=round(progress.speed, 1),
                    eta=round(progress.eta, 1) if progress.eta else None,
                )

        workers = max(1, min(self.cfg.workers, len(track.segments)))
        if workers == 1:
            for segment in track.segments:
                if cancel is not None and cancel.is_set():
                    raise JobCancelled("cancelled")
                worker(segment)
        else:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vidpipe-seg") as pool:
                futures = {pool.submit(worker, segment): segment for segment in track.segments}
                for future in as_completed(futures):
                    if cancel is not None and cancel.is_set():
                        for pending in futures:
                            pending.cancel()
                        raise JobCancelled("cancelled")
                    future.result()  # re-raise the first real failure

        ordered = [paths[key] for key in sorted(paths)]
        if not ordered:
            raise SegmentDownloadError(f"no segments were written for {track.kind}")
        from .media import concat_segments

        output = dest_dir / f"{track.kind}.{track.ext or 'ts'}"
        concat_segments(ordered, output)
        if self.telemetry:
            self.telemetry.event(
                "track_complete", kind=track.kind, segments=len(ordered),
                bytes=progress.bytes, workers=workers,
                seconds=round(time.monotonic() - progress.started, 3),
            )
        return output

    def _download_file(
        self,
        url: str,
        target: Path,
        *,
        referer: str = "",
        cancel: Optional[threading.Event] = None,
        on_progress: Optional[Callable[[TrackProgress], None]] = None,
        job_id: str = "",
    ) -> Path:
        progress = TrackProgress(total_segments=1)
        part = target.with_suffix(target.suffix + ".part")
        resume_from = part.stat().st_size if part.exists() else 0
        headers = {"Range": f"bytes={resume_from}-"} if resume_from else {}
        progress.bytes = resume_from

        def transfer(request_headers: Dict[str, str], mode: str,
                     expected_start: Optional[int]) -> None:
            def note(count: int) -> None:
                progress.bytes += count
                if self.events and progress.bytes % (4 * 1024 * 1024) < count:
                    self.events.publish(
                        "segment_progress", job=job_id, track="progressive",
                        done=0, total=1, bytes=progress.bytes,
                        speed=round(progress.speed, 1), eta=None,
                    )
                if on_progress:
                    on_progress(progress)

            with part.open(mode) as sink:
                self.client.request(
                    url, headers=request_headers, referer=referer, sink=sink,
                    on_chunk=note, cancel=cancel,
                    expected_range_start=expected_start,
                )

        try:
            transfer(headers, "ab" if resume_from else "wb",
                     resume_from if resume_from else None)
        except _RangeResumeRejected:
            part.unlink(missing_ok=True)
            progress.bytes = 0
            transfer({}, "wb", None)
        part.replace(target)
        progress.done_segments = 1
        return target
