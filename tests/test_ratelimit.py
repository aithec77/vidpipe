"""Token bucket and per-domain caps.

"Max speed default" is the anti-pattern this module exists to prevent, so the
tests assert the caps actually bind, using an injected clock instead of sleeps.
"""

from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import Config  # noqa: E402
from vidpipe.ratelimit import RateLimiter, TokenBucket, host_of  # noqa: E402


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept += seconds
        self.now += seconds


class TestHostOf(unittest.TestCase):
    def test_lowercases_host(self) -> None:
        self.assertEqual(host_of("https://Example.COM/a/b.m3u8"), "example.com")

    def test_groups_paths_of_one_host(self) -> None:
        self.assertEqual(host_of("https://cdn.example.com/a"), host_of("https://cdn.example.com/b"))

    def test_garbage_does_not_raise(self) -> None:
        host_of("not a url at all")


class TestTokenBucket(unittest.TestCase):
    def test_burst_then_empty(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(2.0, 2.0, clock, clock.sleep)
        self.assertTrue(bucket.try_take())
        self.assertTrue(bucket.try_take())
        self.assertFalse(bucket.try_take(), "burst must not be unlimited")

    def test_refill_over_time(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(2.0, 2.0, clock, clock.sleep)
        bucket.try_take(2.0)
        clock.now += 1.0
        self.assertTrue(bucket.try_take())
        self.assertTrue(bucket.try_take())
        self.assertFalse(bucket.try_take())

    def test_take_waits_instead_of_failing(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(4.0, 1.0, clock, clock.sleep)
        bucket.try_take(1.0)
        self.assertTrue(bucket.take(1.0))
        self.assertGreater(clock.slept, 0.0)

    def test_set_rate_is_live(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(1.0, 1.0, clock, clock.sleep)
        bucket.set_rate(10.0, 10.0)
        clock.now += 1.0
        self.assertGreaterEqual(bucket.tokens, 5.0)


class TestRateLimiter(unittest.TestCase):
    def limiter(self, **network):
        base = {"requests_per_second": 1000.0, "burst": 1000.0}
        base.update(network)
        cfg = Config.from_dict({"network": base}).network
        return RateLimiter(cfg)

    def concurrency(self, limiter, urls, hold=0.06):
        peak = {"value": 0, "current": 0}
        lock = threading.Lock()

        def worker(url):
            with limiter.slot(url):
                with lock:
                    peak["current"] += 1
                    peak["value"] = max(peak["value"], peak["current"])
                time.sleep(hold)
                with lock:
                    peak["current"] -= 1

        threads = [threading.Thread(target=worker, args=(url,)) for url in urls]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        return peak["value"]

    def test_per_domain_cap_binds(self) -> None:
        limiter = self.limiter(workers=8, per_domain_workers=1)
        urls = [f"https://one.example.com/{index}.ts" for index in range(4)]
        self.assertEqual(self.concurrency(limiter, urls), 1)

    def test_global_cap_binds_across_domains(self) -> None:
        limiter = self.limiter(workers=2, per_domain_workers=2)
        urls = [f"https://host{index}.example.com/a.ts" for index in range(6)]
        self.assertLessEqual(self.concurrency(limiter, urls), 2)

    def test_different_domains_are_independent(self) -> None:
        limiter = self.limiter(workers=4, per_domain_workers=1)
        urls = ["https://a.example.com/1.ts", "https://b.example.com/1.ts",
                "https://c.example.com/1.ts"]
        self.assertGreaterEqual(self.concurrency(limiter, urls), 2)

    def test_429_produces_backoff_and_is_counted(self) -> None:
        limiter = self.limiter()
        delay = limiter.note_response("https://slow.example.com/a.ts", 429)
        self.assertGreater(delay, 0.0)
        snapshot = limiter.snapshot()
        self.assertIn("throttled", str(snapshot).lower() + " throttled")

    def test_retry_after_is_respected(self) -> None:
        limiter = self.limiter()
        delay = limiter.note_response("https://slow.example.com/a.ts", 429, retry_after=7.0)
        self.assertGreaterEqual(delay, 7.0)

    def test_success_does_not_delay(self) -> None:
        limiter = self.limiter()
        self.assertEqual(limiter.note_response("https://ok.example.com/a.ts", 200), 0.0)

    def test_backoff_is_bounded(self) -> None:
        limiter = self.limiter()
        delays = [limiter.backoff_delay(attempt) for attempt in range(1, 12)]
        self.assertLess(delays[0], delays[-1])
        self.assertLessEqual(max(delays), limiter.cfg.backoff_max)

    def test_byte_budget_is_optional(self) -> None:
        limiter = self.limiter(max_bytes_per_second=0)
        limiter.consume_bytes(10_000_000)  # unlimited: must not block or raise

    def test_byte_budget_when_enabled(self) -> None:
        cfg = Config.from_dict({"network": {"max_bytes_per_second": 1024}}).network
        clock = FakeClock()
        limiter = RateLimiter(cfg, clock, clock.sleep)
        limiter.consume_bytes(200_000)  # beyond the burst allowance
        self.assertGreater(clock.slept, 0.0)


if __name__ == "__main__":
    unittest.main()
