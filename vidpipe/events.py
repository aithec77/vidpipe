"""In-process event bus used for progress, level transitions and status.

"Visibility of system status" was a High-severity heuristic violation in the
spec, so progress is a first-class object: every level attempt, byte counter
and mux step publishes here, and both the CLI and the local UI subscribe.
"""

from __future__ import annotations

import itertools
import queue
import threading
import time
from typing import Any, Dict, Iterator, List, Optional


class EventBus:
    def __init__(self, history: int = 400) -> None:
        self._lock = threading.RLock()
        self._seq = itertools.count(1)
        self._history: List[Dict[str, Any]] = []
        self._history_limit = history
        self._subscribers: List["queue.Queue[Dict[str, Any]]"] = []

    def publish(self, type: str, **payload: Any) -> Dict[str, Any]:
        event = {"seq": next(self._seq), "ts": time.time(), "type": type}
        event.update(payload)
        with self._lock:
            self._history.append(event)
            if len(self._history) > self._history_limit:
                del self._history[: len(self._history) - self._history_limit]
            subscribers = list(self._subscribers)
        for sub in subscribers:
            try:
                sub.put_nowait(event)
            except queue.Full:
                pass  # a stalled UI tab must never block a download
        return event

    def subscribe(self, maxsize: int = 2000) -> "queue.Queue[Dict[str, Any]]":
        sub: "queue.Queue[Dict[str, Any]]" = queue.Queue(maxsize=maxsize)
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def unsubscribe(self, sub: "queue.Queue[Dict[str, Any]]") -> None:
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    def history(self, since: int = 0) -> List[Dict[str, Any]]:
        with self._lock:
            return [event for event in self._history if event["seq"] > since]

    def stream(
        self,
        since: int = 0,
        heartbeat: float = 15.0,
        stop: Optional[threading.Event] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Yield backlog then live events. Heartbeats keep SSE proxies awake."""
        sub = self.subscribe()
        try:
            for event in self.history(since):
                yield event
            while not (stop and stop.is_set()):
                try:
                    yield sub.get(timeout=heartbeat)
                except queue.Empty:
                    yield {"seq": 0, "ts": time.time(), "type": "heartbeat"}
        finally:
            self.unsubscribe(sub)


NULL_BUS = EventBus(history=1)
