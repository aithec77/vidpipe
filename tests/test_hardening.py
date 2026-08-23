"""Hardening regressions for 0.12.4.

Each test pins exactly one defect found in the multi-pass audit: every one of
them fails on 0.12.3 and passes here.
"""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.app import App  # noqa: E402
from vidpipe.config import Config  # noqa: E402
from vidpipe.errors import UpdateError  # noqa: E402
from vidpipe.queue import RUNNING, Runner  # noqa: E402
from vidpipe.ratelimit import RateLimiter  # noqa: E402
from vidpipe.server import UiServer, build_handler  # noqa: E402
from vidpipe.ytdlp import YtdlpManager, asset_name  # noqa: E402

PAYLOAD = b"#!/bin/sh\necho fixture\n"


class TagFetcher:
    """Upstream that answers with whatever release tag the test asks for."""

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.bytes_calls = 0

    def get_json(self, url: str):
        return {"tag_name": self.tag}

    def get_bytes(self, url: str) -> bytes:
        self.bytes_calls += 1
        if "SUMS" in url.upper():
            return (hashlib.sha256(PAYLOAD).hexdigest() + "  " + asset_name() + "\n").encode()
        return PAYLOAD


class TestUpdateTagValidation(unittest.TestCase):
    """SEC-01: the release tag is remote input that becomes a filesystem path."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tools"
        self.cfg = Config.from_dict({}).update

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_traversal_tag_is_refused_before_any_download(self) -> None:
        fetcher = TagFetcher("../../../evil")
        manager = YtdlpManager(self.cfg, self.root, None, fetcher)
        with self.assertRaises(UpdateError):
            manager.latest_version()
        self.assertEqual(fetcher.bytes_calls, 0,
                         "an unusable tag must be refused before any byte is fetched")

    def test_install_refuses_an_unsafe_explicit_version(self) -> None:
        manager = YtdlpManager(self.cfg, self.root, None, TagFetcher("2026.08.19"))
        with self.assertRaises(UpdateError):
            manager.install("../../../../escape")
        self.assertEqual(list(Path(self.tmp.name).glob("**/*escape*")), [],
                         "a rejected version must not leave a file behind")

    def test_date_tags_still_install(self) -> None:
        manager = YtdlpManager(self.cfg, self.root, None, TagFetcher("2026.08.19"))
        result = manager.install()
        self.assertEqual(result["status"], "updated")
        self.assertEqual(result["version"], "2026.08.19")


class BrittleStore:
    """JobStore stand-in that fails claim() the way a locked SQLite file does."""

    def __init__(self, failures: int) -> None:
        self.remaining = failures
        self.calls = 0

    def reset_orphans(self) -> int:
        return 0

    def claim(self):
        self.calls += 1
        if self.remaining > 0:
            self.remaining -= 1
            raise sqlite3.OperationalError("database is locked")
        return None

    def counts(self):
        return {}


class TestWorkerSurvivesStoreFailure(unittest.TestCase):
    """BUG-03: an exception from claim() used to end the worker permanently."""

    def test_claim_failure_does_not_end_the_worker(self) -> None:
        store = BrittleStore(failures=2)
        runner = Runner(Config.from_dict({}), store)
        thread = threading.Thread(target=runner._loop, daemon=True)
        thread.start()
        deadline = time.monotonic() + 8.0
        while store.calls < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        alive = thread.is_alive()
        runner._stop.set()
        thread.join(timeout=5)
        self.assertTrue(alive, "the worker thread died on a locked queue database")
        self.assertGreaterEqual(store.calls, 3, "the worker stopped retrying claim()")


class ClaimedJobStore:
    """The job is already RUNNING in the DB but not yet registered by a worker."""

    def __init__(self) -> None:
        self.finished = []

    def cancel(self, job_id: str) -> bool:
        return False

    def get(self, job_id: str):
        return {"id": job_id, "status": RUNNING, "url": "http" + "://127.0.0.1:9/v"}

    def finish(self, job_id: str, status: str, result=None) -> None:
        self.finished.append((job_id, status))

    def counts(self):
        return {}


class TestCancelRace(unittest.TestCase):
    """BUG-04: a cancel in the claim/register window was silently dropped."""

    def test_cancel_before_registration_is_honoured(self) -> None:
        store = ClaimedJobStore()
        seen = {}

        class FakePipeline:
            def run(self, url, **kwargs):
                seen["cancelled_at_start"] = kwargs["cancel"].is_set()
                return SimpleNamespace(status="cancelled",
                                       to_dict=lambda: {"status": "cancelled"})

        runner = Runner(Config.from_dict({}), store,
                        pipeline_factory=lambda cfg: FakePipeline())
        self.assertTrue(runner.cancel("job-1"), "a running job must accept a cancel")
        runner._execute({"id": "job-1", "url": "http" + "://127.0.0.1:9/v", "options": {}})
        self.assertTrue(seen.get("cancelled_at_start"),
                        "the worker started a job the user had already cancelled")
        self.assertEqual(store.finished, [("job-1", "cancelled")])


class TestServerInputValidation(unittest.TestCase):
    """BUG-05 / BUG-06 / BUG-08: the HTTP surface must answer every request."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cfg = Config.from_dict({"output_dir": str(root / "out"),
                                "update": {"channel": "off"}})
        self.app = App(cfg=cfg, home=root / "state")
        self.server = UiServer(self.app, port=0).start()
        self.base = "http" + "://127.0.0.1:" + str(self.server.port)

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def get(self, path: str):
        request = Request(self.base + path, headers={"X-Vidpipe-Token": self.server.token})
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_non_numeric_limit_is_clamped_not_fatal(self) -> None:
        status, payload = self.get("/api/jobs?limit=abc")
        self.assertEqual(status, 200)
        self.assertIn("jobs", payload)

    def test_negative_limit_is_clamped(self) -> None:
        status, payload = self.get("/api/jobs?limit=-99999")
        self.assertEqual(status, 200)
        self.assertIn("jobs", payload)

    def test_malformed_content_length_still_gets_a_response(self) -> None:
        head = ""
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5) as sock:
            sock.sendall((
                "POST /api/jobs?token=" + self.server.token + " HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: abc\r\n\r\n"
            ).encode("ascii"))
            sock.settimeout(5)
            head = sock.recv(64).decode("latin-1")
        self.assertTrue(head.startswith("HTTP/1.1 "),
                        "the handler raised and answered nothing at all")

    def test_ipv6_loopback_host_is_accepted(self) -> None:
        handler_cls = build_handler(self.server)
        handler = handler_cls.__new__(handler_cls)
        handler.headers = {"Host": "[::1]:8677"}
        self.assertTrue(handler._host_ok(), "loopback over IPv6 must not be a bad host")
        handler.headers = {"Host": "evil.example"}
        self.assertFalse(handler._host_ok(), "DNS rebinding must still be refused")

    def test_sse_frames_carry_the_sequence_number(self) -> None:
        event = self.app.events.publish("status", job="fixture", message="hello")
        self.assertGreater(event["seq"], 0)
        chunk = b""
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=5) as sock:
            sock.sendall((
                "GET /api/events?token=" + self.server.token + " HTTP/1.1\r\n"
                "Host: 127.0.0.1\r\n\r\n"
            ).encode("ascii"))
            sock.settimeout(8)
            while b"data:" not in chunk and len(chunk) < 65536:
                part = sock.recv(4096)
                if not part:
                    break
                chunk += part
        text = chunk.decode("utf-8", errors="replace")
        self.assertIn("id: ", text)
        self.assertNotIn("id: 0\n", text,
                         "every frame carried id: 0, so no client could ever resume")


class TestLimiterCounters(unittest.TestCase):
    """BUG-07: stats.bytes was the only counter mutated outside the lock."""

    def test_bytes_are_not_lost_under_concurrency(self) -> None:
        limiter = RateLimiter(Config.from_dict({}).network)

        def burn() -> None:
            for _ in range(500):
                limiter.consume_bytes(1000)

        threads = [threading.Thread(target=burn) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(limiter.stats.bytes, 8 * 500 * 1000,
                         "concurrent consumers lost byte counts")


class TestByteCapClamp(unittest.TestCase):
    """BUG-09: a few-bytes-per-second cap made a download uncancellable."""

    def test_unusably_slow_cap_is_raised_with_a_warning(self) -> None:
        cfg = Config.from_dict({"network": {"max_bytes_per_second": 1}})
        self.assertEqual(cfg.network.max_bytes_per_second, 16384)
        cfg.network.max_bytes_per_second = 5
        self.assertTrue(any("cancellable" in warning for warning in cfg.clamp()))
        self.assertEqual(cfg.network.max_bytes_per_second, 16384)

    def test_zero_still_means_unlimited(self) -> None:
        cfg = Config.from_dict({"network": {"max_bytes_per_second": 0}})
        self.assertEqual(cfg.network.max_bytes_per_second, 0)

    def test_a_usable_cap_is_left_alone(self) -> None:
        cfg = Config.from_dict({"network": {"max_bytes_per_second": 1048576}})
        self.assertEqual(cfg.network.max_bytes_per_second, 1048576)


if __name__ == "__main__":
    unittest.main()
