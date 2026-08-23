"""Runtime yt-dlp update: rank 1 on the roadmap.

The update path is tested offline with a fake fetcher, because the property that
matters is not "can we reach the internet" but "does a failed or mid-flight
update ever leave the user without a working downloader".
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import Config  # noqa: E402
from vidpipe.errors import UpdateError  # noqa: E402
from vidpipe.ytdlp import YtdlpManager, asset_name  # noqa: E402

PAYLOAD = b"#!/bin/sh\necho fake yt-dlp\n"


class FakeFetcher:
    """Serves a release, its checksum file, and can be told to break."""

    def __init__(self, version: str = "2026.08.19", payload: bytes = PAYLOAD,
                 checksum: str | None = None, offline: bool = False) -> None:
        self.version = version
        self.payload = payload
        self.checksum = checksum or hashlib.sha256(payload).hexdigest()
        self.offline = offline
        self.calls: list[str] = []

    def get_json(self, url: str):
        self.calls.append(url)
        if self.offline:
            raise OSError("network unreachable")
        return {"tag_name": self.version, "name": self.version,
                "assets": [{"name": asset_name(),
                            "browser_download_url": f"https://example.com/{asset_name()}"}]}

    def get_bytes(self, url: str) -> bytes:
        self.calls.append(url)
        if self.offline:
            raise OSError("network unreachable")
        if "SUMS" in url.upper():
            return f"{self.checksum}  {asset_name()}\n".encode()
        return self.payload


def fake_runner(version: str):
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, stdout=f"{version}\n", stderr="")
    return run


class UpdateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "tools"
        self.cfg = Config.from_dict({}).update

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def manager(self, fetcher: FakeFetcher, version: str | None = None) -> YtdlpManager:
        return YtdlpManager(self.cfg, self.root, None, fetcher,
                           fake_runner(version or fetcher.version))

    def test_install_writes_versioned_binary_and_pointer(self) -> None:
        fetcher = FakeFetcher()
        manager = self.manager(fetcher)
        result = manager.install()
        self.assertEqual(result["status"], "updated")
        state = manager.state()
        self.assertEqual(state.version, fetcher.version)
        self.assertTrue(manager.pointer_path.exists())
        self.assertTrue(Path(state.path).exists())

    def test_checksum_mismatch_aborts_and_keeps_previous(self) -> None:
        good = FakeFetcher(version="2026.01.01")
        manager = self.manager(good)
        manager.install()
        before = manager.state().version

        broken = FakeFetcher(version="2026.02.02", checksum="0" * 64)
        manager = YtdlpManager(self.cfg, self.root, None, broken, fake_runner("2026.02.02"))
        with self.assertRaises(UpdateError):
            manager.install()
        self.assertEqual(manager.state().version, before,
                         "a corrupt download must never replace a working binary")

    def test_rollback_restores_previous_version(self) -> None:
        first = FakeFetcher(version="2026.01.01")
        manager = self.manager(first)
        manager.install()
        second = FakeFetcher(version="2026.02.02", payload=PAYLOAD + b"# v2\n")
        manager = YtdlpManager(self.cfg, self.root, None, second, fake_runner("2026.02.02"))
        manager.install()
        self.assertEqual(manager.state().version, "2026.02.02")
        manager.rollback()
        self.assertEqual(manager.state().version, "2026.01.01")

    def test_update_is_deferred_while_downloads_run(self) -> None:
        fetcher = FakeFetcher()
        manager = self.manager(fetcher)
        result = manager.maybe_update(busy=lambda: 2)
        self.assertEqual(result["status"], "deferred")
        self.assertEqual(fetcher.calls, [], "no network call while jobs are in flight")

    def test_forced_update_ignores_busy(self) -> None:
        manager = self.manager(FakeFetcher())
        result = manager.maybe_update(busy=lambda: 2, force=True)
        self.assertNotEqual(result["status"], "deferred")

    def test_offline_is_not_an_error(self) -> None:
        manager = self.manager(FakeFetcher(offline=True))
        result = manager.maybe_update(force=True)
        self.assertEqual(result["status"], "offline")

    def test_second_check_is_throttled(self) -> None:
        manager = self.manager(FakeFetcher())
        manager.maybe_update(force=True)
        self.assertFalse(manager.due_for_check())
        self.assertEqual(manager.maybe_update()["status"], "skipped")

    def test_no_op_when_already_current(self) -> None:
        fetcher = FakeFetcher()
        manager = self.manager(fetcher)
        manager.install()
        manager = YtdlpManager(self.cfg, self.root, None, FakeFetcher(),
                               fake_runner(fetcher.version))
        result = manager.maybe_update(force=True)
        self.assertEqual(result["status"], "up_to_date")

    def test_prune_keeps_configured_versions(self) -> None:
        versions = ["2026.01.01", "2026.02.02", "2026.03.03", "2026.04.04"]
        for version in versions:
            manager = YtdlpManager(
                self.cfg, self.root, None,
                FakeFetcher(version=version, payload=PAYLOAD + version.encode()),
                fake_runner(version),
            )
            manager.install()
        manager.prune()
        remaining = sorted(path.name for path in manager.bin_dir.glob("yt-dlp-*"))
        self.assertLessEqual(len(remaining), max(1, self.cfg.keep_versions))
        self.assertEqual(manager.state().version, "2026.04.04")

    def test_age_is_reported_for_the_freshness_metric(self) -> None:
        import datetime
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y.%m.%d")
        manager = self.manager(FakeFetcher(version=today))
        manager.install()
        age = manager.state().age_days
        self.assertIsNotNone(age, "release age drives the freshness metric")
        self.assertLess(age, 1.5)

    def test_disabled_channel_does_nothing(self) -> None:
        cfg = Config.from_dict({"update": {"channel": "off"}}).update
        fetcher = FakeFetcher()
        manager = YtdlpManager(cfg, self.root, None, fetcher, fake_runner(fetcher.version))
        self.assertEqual(manager.maybe_update()["status"], "disabled")
        self.assertEqual(fetcher.calls, [])


if __name__ == "__main__":
    unittest.main()
