"""Level 3 browser discovery and the GUI contract."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vidpipe.levels.level3_sniffer import browser_capture_status, find_browser_executable


class TestBrowserDiscovery(unittest.TestCase):
    def test_explicit_executable_wins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            browser = Path(tmp) / "chrome.exe"
            browser.write_bytes(b"test")
            self.assertEqual(find_browser_executable(str(browser)), str(browser.resolve()))

    def test_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            browser = Path(tmp) / "chromium.exe"
            browser.write_bytes(b"test")
            with patch.dict(os.environ, {"VIDPIPE_CHROMIUM": str(browser)}), \
                    patch("vidpipe.levels.level3_sniffer.shutil.which", return_value=None):
                self.assertEqual(find_browser_executable(), str(browser.resolve()))

    def test_managed_browser_is_ready_with_a_working_driver(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            browser = Path(tmp) / "managed-chromium"
            browser.write_bytes(b"test")

            class Manager:
                def __enter__(self):
                    return SimpleNamespace(chromium=SimpleNamespace(executable_path=str(browser)))

                def __exit__(self, *args):
                    return False

            with patch("vidpipe.levels.level3_sniffer.find_browser_executable", return_value=None):
                status = browser_capture_status(SimpleNamespace(executable_path=None), lambda: Manager())
            self.assertTrue(status["ready"])
            self.assertEqual(status["source"], "playwright")
            self.assertEqual(status["browser"], str(browser.resolve()))

    def test_broken_driver_is_not_reported_as_ready(self) -> None:
        class BrokenManager:
            def __enter__(self):
                raise RuntimeError("driver missing")

            def __exit__(self, *args):
                return False

        with patch("vidpipe.levels.level3_sniffer.find_browser_executable", return_value=None):
            status = browser_capture_status(SimpleNamespace(executable_path=None),
                                            lambda: BrokenManager())
        self.assertFalse(status["ready"])
        self.assertTrue(status["bindings"])
        self.assertIn("driver", status["detail"].lower())


class TestUiContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = (Path(__file__).resolve().parents[1] / "vidpipe" / "ui" / "index.html").read_text(
            encoding="utf-8"
        )

    def test_ui_reads_the_actual_summary_key(self) -> None:
        self.assertIn("config.sniffer_enabled", self.html)

    def test_ui_can_request_a_visible_capture_browser(self) -> None:
        self.assertIn('id="headed"', self.html)
        self.assertIn("headless: !$(\"headed\").checked", self.html)

    def test_ui_includes_level_three_in_job_order(self) -> None:
        self.assertIn("$(\"sniffer\").checked ? [1, 2, 3] : [1, 2]", self.html)

    def test_ui_exposes_extension_pairing(self) -> None:
        self.assertIn("__VIDPIPE_EXTENSION_CODE__", self.html)
        self.assertIn('id="copyExtensionCode"', self.html)


if __name__ == "__main__":
    unittest.main()
