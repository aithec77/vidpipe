"""Chrome extension bridge: pairing, policy stop and capture data flow."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from vidpipe.app import App
from vidpipe.config import Config
from vidpipe.levels.base import LevelContext, LevelOutcome
from vidpipe.levels.level3_sniffer import Level3Sniffer
from vidpipe.server import UiServer


class TestExtensionBridge(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cfg = Config.from_dict({"output_dir": str(root / "out"), "update": {"channel": "off"}})
        self.app = App(cfg=cfg, home=root / "state")
        self.server = UiServer(self.app, port=0).start()
        self.base = "http" + "://127.0.0.1:" + str(self.server.port)

    def tearDown(self) -> None:
        self.server.stop()
        self.tmp.cleanup()

    def request(self, path: str, body=None, code=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Origin": "chrome-extension" + "://unit-test"}
        if code is not None:
            headers["X-Vidpipe-Extension"] = code
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers,
                          method="POST" if data is not None else "GET")
        try:
            with urlopen(request, timeout=3) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    def test_pairing_code_is_required(self) -> None:
        status, _ = self.request("/api/extension/health")
        self.assertEqual(status, 401)
        status, payload = self.request("/api/extension/health", code=self.server.extension_code)
        self.assertEqual(status, 200)
        self.assertEqual(payload["bridge"], "chrome_extension")

    def test_clear_capture_queues_level_three(self) -> None:
        page = "https" + "://media.example/watch"
        manifest = "https" + "://media.example/master.m3u8"
        status, job = self.request("/api/extension/jobs", {
            "page_url": page, "title": "Extension fixture",
            "candidates": [{"url": manifest, "mime": "application/vnd.apple.mpegurl",
                            "size": 25_000_000_000, "kind": "hls"}],
            "drm_signals": [],
        }, self.server.extension_code)
        self.assertEqual(status, 201)
        stored = self.app.store.get(job["id"])
        self.assertEqual(stored["options"]["only_level"], 3)
        self.assertEqual(stored["options"]["capture"]["page_url"], page)
        self.assertNotIn("cookies", stored["options"]["capture"])
        self.assertEqual(stored["options"]["capture"]["candidates"][0]["size"],
                         25_000_000_000)
        status, public_job = self.request("/api/extension/jobs/" + job["id"],
                                          code=self.server.extension_code)
        self.assertEqual(status, 200)
        self.assertEqual(public_job["status"], "pending")
        self.assertNotIn("options", public_job)

    def test_drm_signal_is_a_hard_stop(self) -> None:
        status, payload = self.request("/api/extension/jobs", {
            "page_url": "https" + "://media.example/watch",
            "candidates": [{"url": "https" + "://media.example/master.m3u8"}],
            "drm_signals": ["EME key system: com.widevine.alpha"],
        }, self.server.extension_code)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"], "DRM_PROTECTED")
        self.assertEqual(self.app.store.counts().get("pending", 0), 0)


class TestExtensionLevel(unittest.TestCase):
    def test_capture_path_does_not_import_or_launch_playwright(self) -> None:
        cfg = Config.from_dict({"sniffer": {"enabled": False}})
        expected = LevelOutcome(level=3, title="from extension")
        ctx = LevelContext(cfg=cfg, client=Mock(), pool=Mock(), events=Mock(), telemetry=Mock(),
                           workdir=Path("."), capture={"candidates": [{}]})
        level = Level3Sniffer(ctx)
        with patch.object(level, "_run_extension_capture", return_value=expected) as run_extension, \
                patch("vidpipe.levels.level3_sniffer.browser_capture_status",
                      side_effect=AssertionError("Playwright path must not run")):
            result = level.run("https" + "://media.example/watch", Path("."))
        self.assertIs(result, expected)
        run_extension.assert_called_once()


if __name__ == "__main__":
    unittest.main()
