"""Process-wide wiring shared by the CLI and the local UI server.

The CLI and GUI must produce the same result for the same job, so they must
not each assemble their own stack. Both build an `App`; the GUI is a thin HTTP
skin over exactly these objects.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Optional

from .config import Config, state_dir
from .events import EventBus
from .pipeline import Pipeline
from .queue import JobStore, Runner
from .telemetry import Telemetry
from .ytdlp import YtdlpManager


class App:
    def __init__(self, cfg: Optional[Config] = None, home: Optional[Path] = None) -> None:
        self.cfg = cfg or Config.load()
        self.warnings = self.cfg.clamp()
        self.home = Path(home or state_dir())
        self.events = EventBus()
        self.telemetry = Telemetry(
            self.home / "telemetry.jsonl", enabled=self.cfg.telemetry_enabled
        )
        self.manager = YtdlpManager(
            self.cfg.update, self.home / "tools", telemetry=self.telemetry
        )
        self.store = JobStore(self.home / "queue.db")
        self.runner = Runner(
            self.cfg, self.store, events=self.events, telemetry=self.telemetry,
            manager=self.manager,
            pipeline_factory=lambda cfg: Pipeline(
                cfg, events=self.events, telemetry=self.telemetry, manager=self.manager,
                work_root=self.home / "work",
            ),
        )
        self._update_thread: Optional[threading.Thread] = None

    # ---- lifecycle -----------------------------------------------------
    def note_session(self) -> Dict[str, Any]:
        state = self.manager.state()
        self.telemetry.event(
            "session_start", ytdlp_version=state.version, ytdlp_age_days=state.age_days,
            ytdlp_source=state.source, preset=self.cfg.preset,
            workers=self.cfg.network.workers, sniffer=self.cfg.sniffer.enabled,
        )
        for warning in self.warnings:
            self.events.publish("warning", message=warning)
        return state.to_dict()

    def start(self, background_update: bool = True) -> None:
        self.note_session()
        self.runner.start()
        if background_update and self.cfg.update.check_on_launch:
            self.check_update_async()

    def check_update_async(self) -> None:
        if self._update_thread and self._update_thread.is_alive():
            return

        def work() -> None:
            result = self.manager.maybe_update(busy=self.runner.active_count)
            if result.get("status") == "updated":
                self.events.publish(
                    "update", status="updated", version=result.get("version"),
                    message=f"Updated extractor engine to {result.get('version')}",
                )
            elif result.get("status") in ("failed", "offline"):
                self.events.publish(
                    "update", status=result["status"],
                    message="Could not check for a yt-dlp update; continuing with the installed version.",
                )

        self._update_thread = threading.Thread(target=work, name="vidpipe-update", daemon=True)
        self._update_thread.start()

    def shutdown(self) -> None:
        self.runner.stop()

    # ---- helpers -------------------------------------------------------
    def pipeline(self, cfg: Optional[Config] = None) -> Pipeline:
        return Pipeline(
            cfg or self.cfg, events=self.events, telemetry=self.telemetry,
            manager=self.manager, work_root=self.home / "work",
        )

    def state(self) -> Dict[str, Any]:
        return {
            "config": self.cfg.summary(),
            "ytdlp": self.manager.state().to_dict(),
            "queue": self.runner.snapshot(),
            "jobs": self.store.list_jobs(limit=50),
            "warnings": self.warnings,
        }
