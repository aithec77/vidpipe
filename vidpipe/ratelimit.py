"""Token buckets, per-domain caps, and adaptive back-off.

The ban you get is almost always self-inflicted, so throttling lives *below*
every fetch path (Level 1 passes equivalent limits down to yt-dlp). Clock and
sleep are injectable so the behaviour is unit-testable without real time.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, Optional
from urllib.parse import urlsplit

from .config import NetworkConfig


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


class TokenBucket:
    """Classic token bucket. `rate` tokens/second, `burst` capacity."""

    def __init__(
        self,
        rate: float,
        burst: float,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.rate = max(0.01, float(rate))
        self.burst = max(1.0, float(burst))
        self._tokens = self.burst
        self._clock = clock
        self._sleep = sleep
        self._updated = clock()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._updated = now
        self._tokens = min(self.burst, self._tokens + elapsed * self.rate)

    def try_take(self, tokens: float = 1.0) -> bool:
        with self._lock:
            self._refill()
            if self._tokens >= tokens:
                self._tokens -= tokens
                return True
            return False

    def take(self, tokens: float = 1.0, timeout: Optional[float] = None) -> bool:
        # A network read can be larger than the bucket capacity (for example a
        # 256 KiB chunk under a 1 KiB/s cap). Waiting for that many tokens in a
        # smaller bucket can never succeed, so charge oversized reads in
        # capacity-sized slices while preserving one deadline.
        remaining = max(0.0, float(tokens))
        deadline = None if timeout is None else self._clock() + timeout
        while remaining > 0.0:
            charge = min(remaining, self.burst)
            while True:
                with self._lock:
                    self._refill()
                    if self._tokens >= charge:
                        self._tokens -= charge
                        break
                    needed = (charge - self._tokens) / self.rate
                if deadline is not None and self._clock() + needed > deadline:
                    return False
                self._sleep(min(max(needed, 0.005), 1.0))
            remaining -= charge
        return True

    def set_rate(self, rate: float, burst: Optional[float] = None) -> None:
        with self._lock:
            self._refill()
            self.rate = max(0.01, float(rate))
            if burst is not None:
                self.burst = max(1.0, float(burst))
                self._tokens = min(self._tokens, self.burst)

    @property
    def tokens(self) -> float:
        with self._lock:
            self._refill()
            return self._tokens


@dataclass
class DomainState:
    bucket: TokenBucket
    semaphore: threading.BoundedSemaphore
    base_rate: float
    requests: int = 0
    blocks: int = 0        # 429/403 seen
    penalties: int = 0
    last_block: float = 0.0


@dataclass
class LimiterStats:
    requests: int = 0
    blocks: int = 0
    penalties: int = 0
    bytes: int = 0
    domains: Dict[str, Dict[str, float]] = field(default_factory=dict)


class RateLimiter:
    """Global worker cap + per-domain worker cap + per-domain token bucket."""

    def __init__(
        self,
        cfg: NetworkConfig,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self._clock = clock
        self._sleep = sleep
        self._global = threading.BoundedSemaphore(max(1, cfg.workers))
        self._domains: Dict[str, DomainState] = {}
        self._lock = threading.Lock()
        self._byte_bucket = (
            TokenBucket(cfg.max_bytes_per_second, max(cfg.max_bytes_per_second, 65536), clock, sleep)
            if cfg.max_bytes_per_second > 0
            else None
        )
        self.stats = LimiterStats()

    def _state(self, host: str) -> DomainState:
        with self._lock:
            state = self._domains.get(host)
            if state is None:
                state = DomainState(
                    bucket=TokenBucket(
                        self.cfg.requests_per_second, self.cfg.burst, self._clock, self._sleep
                    ),
                    semaphore=threading.BoundedSemaphore(max(1, self.cfg.per_domain_workers)),
                    base_rate=self.cfg.requests_per_second,
                )
                self._domains[host] = state
            return state

    @contextmanager
    def slot(self, url: str) -> Iterator[None]:
        host = host_of(url) or "-"
        state = self._state(host)
        self._global.acquire()
        try:
            state.semaphore.acquire()
            try:
                state.bucket.take(1.0)
                with self._lock:
                    state.requests += 1
                    self.stats.requests += 1
                yield
            finally:
                state.semaphore.release()
        finally:
            self._global.release()

    def note_response(self, url: str, status: int, retry_after: Optional[float] = None) -> float:
        """Return the number of seconds the caller should wait before retrying."""
        host = host_of(url) or "-"
        state = self._state(host)
        if status not in (429, 403, 503):
            return 0.0
        with self._lock:
            state.blocks += 1
            self.stats.blocks += 1
            state.last_block = self._clock()
        wait = float(retry_after) if retry_after else min(self.cfg.backoff_max, 5.0)
        if self.cfg.adaptive:
            new_rate = max(0.2, state.bucket.rate / 2.0)
            if new_rate < state.bucket.rate:
                state.bucket.set_rate(new_rate)
                with self._lock:
                    state.penalties += 1
                    self.stats.penalties += 1
        return wait

    def note_success(self, url: str) -> None:
        """Slowly walk a penalised domain back toward its configured rate."""
        if not self.cfg.adaptive:
            return
        state = self._state(host_of(url) or "-")
        if state.bucket.rate < state.base_rate:
            state.bucket.set_rate(min(state.base_rate, state.bucket.rate * 1.15))

    def consume_bytes(self, count: int) -> None:
        # Every other counter is mutated under _lock; this one was not, so with
        # `workers` segment threads the read-modify-write races and bytes are
        # silently lost, corrupting avg_throughput_bps. The bucket is charged
        # outside the lock because take() sleeps.
        amount = int(count)
        with self._lock:
            self.stats.bytes += amount
        if self._byte_bucket is not None and amount > 0:
            self._byte_bucket.take(float(amount))

    def backoff_delay(self, attempt: int) -> float:
        base = self.cfg.backoff_base * (2 ** max(0, attempt - 1))
        return min(self.cfg.backoff_max, base)

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            domains = {
                host: {
                    "requests": state.requests,
                    "blocks": state.blocks,
                    "penalties": state.penalties,
                    "rate": round(state.bucket.rate, 3),
                }
                for host, state in self._domains.items()
            }
            return {
                "requests": self.stats.requests,
                "blocks": self.stats.blocks,
                "penalties": self.stats.penalties,
                "bytes": self.stats.bytes,
                "workers": self.cfg.workers,
                "per_domain_workers": self.cfg.per_domain_workers,
                "requests_per_second": self.cfg.requests_per_second,
                "domains": domains,
            }
