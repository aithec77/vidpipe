"""Durable queue and the bounded job runner.

The queue is the piece that must survive a yt-dlp update, so restart-safety
(`reset_orphans`) and single-claim semantics are tested explicitly.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import Config  # noqa: E402
from vidpipe.events import EventBus  # noqa: E402
from vidpipe.queue import JobStore, Runner, deep_merge  # noqa: E402
from vidpipe.telemetry import Telemetry  # noqa: E402


class FakeResult:
    def __init__(self, status: str = "ok", level: int = 1) -> None:
        self.status = status
        self.level = level

    def to_dict(self):
        return {"status": self.status, "level": self.level, "path": "/tmp/out.mkv",
                "title": "clip", "attempts": [], "error": None}


class FakePipeline:
    def __init__(self, status: str = "ok", boom: bool = False, delay: float = 0.0) -> None:
        self.status = status
        self.boom = boom
        self.delay = delay
        self.calls = []

    def run(self, url, only_level=None, job_id=None, cancel=None, on_status=None):
        self.calls.append({"url": url, "only_level": only_level, "job_id": job_id})
        if self.delay:
            time.sleep(self.delay)
        if self.boom:
            raise RuntimeError("pipeline exploded")
        return FakeResult(self.status)


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.tmp.name) / "queue.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_add_and_get(self) -> None:
        job = self.store.add("http://example.com/a", {"only_level": 2})
        stored = self.store.get(job["id"])
        self.assertEqual(stored["url"], "http://example.com/a")
        self.assertEqual(stored["status"], "pending")
        self.assertEqual(stored["options"]["only_level"], 2)

    def test_claim_is_exclusive(self) -> None:
        self.store.add("http://example.com/a")
        first = self.store.claim()
        self.assertIsNotNone(first)
        self.assertIsNone(self.store.claim(), "a job must not be claimed twice")
        self.assertEqual(self.store.get(first["id"])["status"], "running")

    def test_claim_is_fifo(self) -> None:
        first = self.store.add("http://example.com/first")
        time.sleep(0.01)
        self.store.add("http://example.com/second")
        self.assertEqual(self.store.claim()["id"], first["id"])

    def test_finish_records_result(self) -> None:
        job = self.store.add("http://example.com/a")
        self.store.claim()
        self.store.finish(job["id"], "done", {"path": "/out/a.mkv", "level": 2, "title": "a"})
        stored = self.store.get(job["id"])
        self.assertEqual(stored["status"], "done")
        self.assertEqual(stored["path"], "/out/a.mkv")
        self.assertEqual(stored["level"], 2)

    def test_cancel_only_pending(self) -> None:
        job = self.store.add("http://example.com/a")
        self.assertTrue(self.store.cancel(job["id"]))
        self.assertFalse(self.store.cancel(job["id"]))

    def test_requeue_failed(self) -> None:
        job = self.store.add("http://example.com/a")
        self.store.claim()
        self.store.finish(job["id"], "failed", {"error": {"code": "NO_MEDIA_FOUND"}})
        self.assertTrue(self.store.requeue(job["id"]))
        self.assertEqual(self.store.get(job["id"])["status"], "pending")

    def test_reset_orphans_after_crash(self) -> None:
        self.store.add("http://example.com/a")
        self.store.claim()
        self.assertEqual(self.store.reset_orphans(), 1)
        self.assertEqual(self.store.counts().get("pending"), 1)

    def test_clear_finished_keeps_pending(self) -> None:
        done = self.store.add("http://example.com/done")
        self.store.claim()
        self.store.finish(done["id"], "done", {})
        self.store.add("http://example.com/pending")
        self.assertEqual(self.store.clear_finished(), 1)
        self.assertEqual(self.store.counts().get("pending"), 1)

    def test_survives_reopen(self) -> None:
        self.store.add("http://example.com/a")
        reopened = JobStore(self.store.path)
        self.assertEqual(len(reopened.list_jobs()), 1)


class RunnerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = JobStore(Path(self.tmp.name) / "queue.db")
        self.cfg = Config.from_dict({"pipeline": {"max_job_concurrency": 1}})
        self.events = EventBus()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def runner(self, pipeline: FakePipeline) -> Runner:
        return Runner(
            self.cfg, self.store, events=self.events,
            telemetry=Telemetry(None, enabled=False), manager=None,
            pipeline_factory=lambda cfg: pipeline,
        )

    def wait_for(self, predicate, timeout: float = 5.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return False

    def test_job_runs_and_is_recorded(self) -> None:
        pipeline = FakePipeline()
        runner = self.runner(pipeline)
        runner.start()
        try:
            job = runner.submit("http://example.com/a", {"only_level": 2})
            self.assertTrue(self.wait_for(
                lambda: self.store.get(job["id"])["status"] == "done"))
            self.assertEqual(pipeline.calls[0]["only_level"], 2)
            self.assertEqual(pipeline.calls[0]["job_id"], job["id"])
        finally:
            runner.stop()

    def test_pipeline_crash_does_not_kill_the_worker(self) -> None:
        runner = self.runner(FakePipeline(boom=True))
        runner.start()
        try:
            first = runner.submit("http://example.com/boom")
            self.assertTrue(self.wait_for(
                lambda: self.store.get(first["id"])["status"] == "failed"))
            stored = self.store.get(first["id"])
            self.assertEqual(stored["result"]["error"]["code"], "internal")
            second = runner.submit("http://example.com/after")
            self.assertTrue(self.wait_for(
                lambda: self.store.get(second["id"])["status"] in ("done", "failed")),
                "the worker must keep processing after a crash")
        finally:
            runner.stop()

    def test_pending_job_can_be_cancelled(self) -> None:
        runner = self.runner(FakePipeline(delay=0.4))
        runner.start()
        try:
            runner.submit("http://example.com/slow")
            queued = runner.submit("http://example.com/queued")
            self.assertTrue(runner.cancel(queued["id"]))
            self.assertEqual(self.store.get(queued["id"])["status"], "cancelled")
        finally:
            runner.stop()

    def test_per_job_config_override(self) -> None:
        runner = self.runner(FakePipeline())
        merged = runner.config_for({"config": {"network": {"workers": 7}}})
        self.assertEqual(merged.network.workers, 7)
        self.assertEqual(self.cfg.network.workers, Config.from_dict({}).network.workers,
                         "a per-job override must not mutate the app config")

    def test_snapshot_shape(self) -> None:
        runner = self.runner(FakePipeline())
        snapshot = runner.snapshot()
        for key in ("counts", "running", "workers", "preset"):
            self.assertIn(key, snapshot)


class MergeTest(unittest.TestCase):
    def test_deep_merge_is_recursive_and_pure(self) -> None:
        base = {"a": 1, "n": {"x": 1, "y": 2}}
        merged = deep_merge(base, {"n": {"y": 9}, "b": 2})
        self.assertEqual(merged, {"a": 1, "n": {"x": 1, "y": 9}, "b": 2})
        self.assertEqual(base["n"]["y"], 2)


if __name__ == "__main__":
    unittest.main()
