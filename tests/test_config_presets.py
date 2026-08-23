"""Presets, clamping and persistence.

The interesting assertion here is the clamp: "max speed default" is on the
anti-pattern watchlist, so the config layer must refuse to hand out 32 workers
unless the user explicitly accepted the ban risk.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import (  # noqa: E402
    HARD_WORKER_CEILING, PRESETS, SAFE_WORKER_CEILING, Config,
)


class TestPresets(unittest.TestCase):
    def test_default_is_conservative(self) -> None:
        cfg = Config.from_dict({})
        self.assertEqual(cfg.preset, "balanced")
        self.assertLessEqual(cfg.network.workers, 4)
        self.assertEqual(cfg.pipeline.order[:2], [1, 2])
        self.assertFalse(cfg.sniffer.enabled, "Chromium must not be on by default")
        self.assertTrue(cfg.mux.strict_av)
        self.assertTrue(cfg.subtitles.enabled)
        self.assertTrue(cfg.subtitles.chapters)
        self.assertEqual(cfg.sniffer.min_media_bytes, 0)

    def test_every_preset_is_declared(self) -> None:
        for name in ("safe", "balanced", "fast", "max-compat"):
            self.assertIn(name, PRESETS)

    def test_safe_preset(self) -> None:
        cfg = Config.from_dict({}).apply_preset("safe")
        self.assertEqual(cfg.network.workers, 2)
        self.assertLessEqual(cfg.network.requests_per_second, 1.0)
        self.assertEqual(cfg.pipeline.max_job_concurrency, 1)

    def test_fast_preset_stays_under_safe_ceiling(self) -> None:
        cfg = Config.from_dict({}).apply_preset("fast")
        self.assertEqual(cfg.network.workers, 8)
        self.assertLessEqual(cfg.network.workers, SAFE_WORKER_CEILING)
        self.assertEqual(cfg.clamp(), [], "the shipped Fast preset must not warn")

    def test_max_compat_enables_sniffer_last(self) -> None:
        cfg = Config.from_dict({}).apply_preset("max-compat")
        self.assertTrue(cfg.sniffer.enabled)
        self.assertEqual(cfg.pipeline.order, [1, 2, 3])
        self.assertEqual(cfg.mux.container, "mkv")

    def test_manual_sniffer_enable_extends_inherited_order(self) -> None:
        cfg = Config.from_dict({
            "pipeline": {"order": [1, 2]},
            "sniffer": {"enabled": True},
        })
        self.assertEqual(cfg.pipeline.order, [1, 2, 3])

    def test_summary_exposes_ui_sniffer_fields(self) -> None:
        summary = Config.from_dict({"sniffer": {"enabled": True, "headless": False}}).summary()
        self.assertTrue(summary["sniffer"])
        self.assertTrue(summary["sniffer_enabled"])
        self.assertFalse(summary["sniffer_headless"])


class TestClamp(unittest.TestCase):
    def test_workers_clamped_without_consent(self) -> None:
        cfg = Config()
        cfg.network.workers = 64
        warnings = cfg.clamp()
        self.assertEqual(cfg.network.workers, SAFE_WORKER_CEILING)
        self.assertTrue(any("worker" in warning.lower() for warning in warnings), warnings)
        # from_dict clamps on the way in, so a stored config is never unsafe
        self.assertEqual(Config.from_dict({"network": {"workers": 64}}).network.workers,
                         SAFE_WORKER_CEILING)

    def test_workers_allowed_with_explicit_consent(self) -> None:
        cfg = Config.from_dict({"network": {"workers": 64, "acknowledged_risk": True}})
        cfg.clamp()
        self.assertEqual(cfg.network.workers, HARD_WORKER_CEILING)

    def test_rate_limit_floor(self) -> None:
        cfg = Config.from_dict({"network": {"requests_per_second": 0}})
        cfg.clamp()
        self.assertGreater(cfg.network.requests_per_second, 0)

    def test_optional_media_size_filter_cannot_be_negative(self) -> None:
        cfg = Config.from_dict({"sniffer": {"min_media_bytes": -10}})
        self.assertEqual(cfg.sniffer.min_media_bytes, 0)

    def test_unknown_preset_rejected(self) -> None:
        with self.assertRaises(Exception):
            Config.from_dict({}).apply_preset("ludicrous")


class TestQualityAndRoundTrip(unittest.TestCase):
    def test_quality_height(self) -> None:
        self.assertIsNone(Config.from_dict({"quality": "best"}).quality_height())
        self.assertEqual(Config.from_dict({"quality": "1080p"}).quality_height(), 1080)

    def test_audio_only(self) -> None:
        cfg = Config.from_dict({"quality": "audio"})
        self.assertTrue(cfg.audio_only())
        self.assertFalse(Config.from_dict({"quality": "720p"}).audio_only())

    def test_partial_dict_keeps_other_defaults(self) -> None:
        cfg = Config.from_dict({"network": {"workers": 3}})
        self.assertEqual(cfg.network.workers, 3)
        self.assertEqual(cfg.network.retries, Config.from_dict({}).network.retries)

    def test_save_load_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            cfg = Config.from_dict({"quality": "720p", "network": {"workers": 5}})
            cfg.save(path)
            loaded = Config.load(path)
            self.assertEqual(loaded.quality, "720p")
            self.assertEqual(loaded.network.workers, 5)

    def test_summary_is_json_safe(self) -> None:
        import json

        json.dumps(Config.from_dict({}).summary())


if __name__ == "__main__":
    unittest.main()
