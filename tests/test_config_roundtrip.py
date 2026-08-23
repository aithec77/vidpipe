"""The settings the UI shows must be the settings the server stores.

The reported symptom was "mp4 snaps back to mkv" and "workers cannot go above
4". Neither was a validation bug: the UI read the flat `summary()` shape but
only ever posted the container and worker count inside a per-job payload, so
/api/config never saw them, and the next refresh redrew the widgets from the
unchanged stored config. Worse, a flat {"container": "mp4"} posted by hand was
dropped in silence, because Config has no attribute of that name.

Every test below fails on 0.12.4.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.app import App
from vidpipe.config import Config, config_path, normalize_config_input
from vidpipe.server import _apply_config


class NormalizeInputTests(unittest.TestCase):
    def test_flat_container_is_routed_into_mux(self) -> None:
        data, unknown = normalize_config_input({"container": "mp4"})
        self.assertEqual(data, {"mux": {"container": "mp4"}})
        self.assertEqual(unknown, [])

    def test_flat_workers_is_routed_into_network(self) -> None:
        data, unknown = normalize_config_input({"workers": 6})
        self.assertEqual(data, {"network": {"workers": 6}})
        self.assertEqual(unknown, [])

    def test_nested_wins_over_flat(self) -> None:
        data, _ = normalize_config_input(
            {"container": "mkv", "mux": {"container": "mp4"}}
        )
        self.assertEqual(data["mux"]["container"], "mp4")

    def test_top_level_fields_are_left_alone(self) -> None:
        data, unknown = normalize_config_input({"quality": "1080p"})
        self.assertEqual(data, {"quality": "1080p"})
        self.assertEqual(unknown, [])

    def test_unknown_keys_are_reported_not_dropped(self) -> None:
        data, unknown = normalize_config_input({"colour_scheme": "dark"})
        self.assertEqual(data, {})
        self.assertEqual(unknown, ["colour_scheme"])

    def test_summary_is_accepted_as_input(self) -> None:
        cfg = Config()
        cfg.mux.container = "mp4"
        cfg.network.workers = 6
        restored = Config.from_dict(cfg.summary())
        self.assertEqual(restored.mux.container, "mp4")
        self.assertEqual(restored.network.workers, 6)

    def test_clamp_can_be_deferred_to_the_caller(self) -> None:
        cfg = Config.from_dict({"network": {"workers": 12}}, clamp=False)
        self.assertEqual(cfg.network.workers, 12)
        self.assertTrue(cfg.clamp())
        self.assertEqual(cfg.network.workers, 8)


class ApplyConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        # Point the state directory at the sandbox so running the suite can
        # never overwrite a real user's config.json.
        self.previous = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(root / "state_home")
        cfg = Config.from_dict(
            {"output_dir": str(root / "out"), "update": {"channel": "off"}}
        )
        self.app = App(cfg=cfg, home=root / "state")

    def tearDown(self) -> None:
        if self.previous is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.previous
        self.tmp.cleanup()

    def test_nested_container_is_kept(self) -> None:
        _apply_config(self.app, {"mux": {"container": "mp4"}})
        self.assertEqual(self.app.cfg.mux.container, "mp4")
        self.assertEqual(self.app.cfg.summary()["container"], "mp4")
        self.assertEqual(self.app.warnings, [])

    def test_flat_container_is_kept(self) -> None:
        _apply_config(self.app, {"container": "mp4"})
        self.assertEqual(self.app.cfg.mux.container, "mp4")

    def test_container_survives_a_restart(self) -> None:
        _apply_config(self.app, {"mux": {"container": "mp4"}})
        self.assertTrue(config_path().exists())
        self.assertEqual(Config.load().mux.container, "mp4")

    def test_six_workers_are_not_clamped(self) -> None:
        _apply_config(self.app, {"network": {"workers": 6}})
        self.assertEqual(self.app.cfg.network.workers, 6)
        self.assertEqual(self.app.warnings, [])

    def test_above_the_safe_ceiling_needs_the_acknowledgement(self) -> None:
        _apply_config(self.app, {"network": {"workers": 12}})
        self.assertEqual(self.app.cfg.network.workers, 8)
        self.assertTrue(self.app.warnings)

    def test_the_acknowledgement_unlocks_it(self) -> None:
        _apply_config(
            self.app,
            {"network": {"workers": 12, "acknowledged_risk": True}},
        )
        self.assertEqual(self.app.cfg.network.workers, 12)
        self.assertIs(self.app.cfg.summary()["acknowledged_risk"], True)

    def test_an_explicit_field_beats_the_preset_in_the_same_request(self) -> None:
        _apply_config(self.app, {"preset": "safe", "network": {"workers": 6}})
        self.assertEqual(self.app.cfg.preset, "safe")
        self.assertEqual(self.app.cfg.network.workers, 6)

    def test_unrelated_settings_are_not_reset(self) -> None:
        _apply_config(self.app, {"network": {"workers": 6}})
        _apply_config(self.app, {"mux": {"container": "mp4"}})
        self.assertEqual(self.app.cfg.network.workers, 6)
        self.assertEqual(self.app.cfg.mux.container, "mp4")

    def test_the_whole_ui_payload_is_applied_at_once(self) -> None:
        _apply_config(
            self.app,
            {
                "quality": "1080p",
                "mux": {"container": "mp4"},
                "network": {"workers": 7, "acknowledged_risk": False},
                "subtitles": {"enabled": False, "chapters": False,
                              "languages": ["ru", "en"]},
            },
        )
        summary = self.app.cfg.summary()
        self.assertEqual(summary["quality"], "1080p")
        self.assertEqual(summary["container"], "mp4")
        self.assertEqual(summary["workers"], 7)
        self.assertIs(summary["subtitles"], False)

    def test_an_unknown_setting_warns_instead_of_failing(self) -> None:
        _apply_config(self.app, {"colour_scheme": "dark"})
        self.assertTrue(any("colour_scheme" in text for text in self.app.warnings))

    def test_an_invalid_container_still_falls_back(self) -> None:
        _apply_config(self.app, {"mux": {"container": "avi"}})
        self.assertEqual(self.app.cfg.mux.container, "mkv")
        self.assertTrue(self.app.warnings)


if __name__ == "__main__":
    unittest.main()
