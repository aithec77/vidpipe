"""Local-only telemetry (append-only JSONL) plus the go/no-go aggregator.

The spec lists nine instrumentation needs. They are implemented as named
events here so `vidpipe metrics --go-no-go` can answer the launch gates
without a backend, a vendor SDK, or a network call. Nothing leaves the disk.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional

MAX_BYTES = 8 * 1024 * 1024


class Telemetry:
    def __init__(
        self,
        path: Optional[Path] = None,
        enabled: bool = True,
        session_id: Optional[str] = None,
    ) -> None:
        self.enabled = enabled and path is not None
        self.path = Path(path) if path else None
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        if self.enabled and self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def event(self, name: str, **fields: Any) -> Dict[str, Any]:
        record = {"ts": time.time(), "session": self.session_id, "event": name}
        record.update(fields)
        if not self.enabled or self.path is None:
            return record
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            try:
                self._rotate_if_needed()
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
            except OSError:
                self.enabled = False  # telemetry must never break a download
        return record

    def _rotate_if_needed(self) -> None:
        if self.path is None or not self.path.exists():
            return
        if self.path.stat().st_size < MAX_BYTES:
            return
        backup = self.path.with_suffix(self.path.suffix + ".1")
        try:
            os.replace(self.path, backup)
        except OSError:
            pass

    # ---- reading ------------------------------------------------------
    @staticmethod
    def read(path: Path) -> Iterator[Dict[str, Any]]:
        path = Path(path)
        for candidate in (path.with_suffix(path.suffix + ".1"), path):
            if not candidate.is_file():
                continue
            with candidate.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue


def _rate(hit: int, total: int) -> Optional[float]:
    return None if total <= 0 else hit / total


def aggregate(events: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """Turn raw events into the metrics the roadmap actually gates on."""
    per_host: Dict[str, Counter] = defaultdict(Counter)
    level_success: Counter = Counter()
    finished = 0
    failures: Counter = Counter()
    silent_blocked = 0
    av_jobs = 0
    av_ok = 0
    subs_available = 0
    subs_embedded = 0
    sessions: set = set()
    ytdlp_age: List[float] = []
    updates = Counter()
    sniffer_launched = 0
    sniffer_captured = 0
    http_status: Counter = Counter()
    requests = 0
    retries = 0
    bytes_total = 0
    seconds_total = 0.0
    ttfb: List[float] = []
    to_playable: List[float] = []
    drm_aborts = 0
    signal_hits: Counter = Counter()
    signal_attempts: Counter = Counter()
    crashes = 0

    for record in events:
        name = record.get("event")
        sessions.add(record.get("session"))
        if name == "job_finished":
            finished += 1
            host = record.get("host") or "?"
            level = record.get("level")
            status = record.get("status")
            per_host[host][f"level{level}" if status == "ok" else "fail"] += 1
            if status == "ok":
                level_success[f"level{level}"] += 1
            else:
                level_success["fail"] += 1
                failures[record.get("error_code") or "UNKNOWN"] += 1
            if record.get("expected_av"):
                av_jobs += 1
                if status == "ok" and record.get("has_audio") and record.get("has_video"):
                    av_ok += 1
            if record.get("subs_available"):
                subs_available += 1
                if record.get("subs_embedded"):
                    subs_embedded += 1
            if record.get("time_to_playable_s"):
                to_playable.append(float(record["time_to_playable_s"]))
        elif name == "silent_file_blocked":
            silent_blocked += 1
        elif name == "session_start":
            if record.get("ytdlp_age_days") is not None:
                ytdlp_age.append(float(record["ytdlp_age_days"]))
        elif name == "update_result":
            updates[record.get("status", "unknown")] += 1
        elif name == "sniffer_launched":
            sniffer_launched += 1
        elif name == "sniffer_captured":
            sniffer_captured += 1
        elif name == "http_response":
            requests += 1
            http_status[str(record.get("status"))] += 1
        elif name == "segment_retry":
            retries += 1
        elif name == "throughput":
            bytes_total += int(record.get("bytes", 0))
            seconds_total += float(record.get("seconds", 0.0))
        elif name == "first_byte":
            ttfb.append(float(record.get("seconds", 0.0)))
        elif name == "drm_abort":
            drm_aborts += 1
        elif name == "level2_signal":
            signal_attempts[record.get("signal", "?")] += 1
            if record.get("hit"):
                signal_hits[record.get("signal", "?")] += 1
        elif name == "crash":
            crashes += 1

    blocked = http_status.get("429", 0) + http_status.get("403", 0)
    return {
        "jobs_finished": finished,
        "level_success": dict(level_success),
        "level_success_rate": {
            key: _rate(value, finished) for key, value in level_success.items()
        },
        "per_host": {host: dict(counter) for host, counter in sorted(per_host.items())},
        "failures": dict(failures),
        "playable_av_rate": _rate(av_ok, av_jobs),
        "silent_file_rate": _rate(silent_blocked, max(av_jobs, silent_blocked)),
        "silent_files_blocked": silent_blocked,
        "subtitle_embed_rate": _rate(subs_embedded, subs_available),
        "ytdlp_age_days_avg": (sum(ytdlp_age) / len(ytdlp_age)) if ytdlp_age else None,
        "ytdlp_fresh_session_rate": _rate(
            sum(1 for age in ytdlp_age if age <= 7), len(ytdlp_age)
        ),
        "update_counts": dict(updates),
        "update_success_rate": _rate(
            updates.get("updated", 0),
            updates.get("updated", 0) + updates.get("failed", 0) + updates.get("rolled_back", 0),
        ),
        "sniffer_launches": sniffer_launched,
        "sniffer_capture_rate": _rate(sniffer_captured, sniffer_launched),
        "http_status": dict(http_status),
        "block_signal_rate": _rate(blocked, requests),
        "requests": requests,
        "segment_retries": retries,
        "avg_throughput_bps": (bytes_total / seconds_total) if seconds_total > 0 else None,
        "ttfb_median_s": _median(ttfb),
        "time_to_playable_median_s": _median(to_playable),
        "drm_aborts": drm_aborts,
        "level2_signal_hit_rate": {
            signal: _rate(signal_hits.get(signal, 0), count)
            for signal, count in sorted(signal_attempts.items())
        },
        "sessions": len([s for s in sessions if s]),
        "crashes": crashes,
        "crash_free_session_rate": _rate(
            max(len([s for s in sessions if s]) - crashes, 0), len([s for s in sessions if s])
        ),
    }


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2


# Launch gates, straight from the spec's Go/No-Go section.
GO_NO_GO = [
    ("silent_file_rate", "<=", 0.02, "Silent-file rate <= 2% on DASH/HLS corpus"),
    ("playable_av_rate", ">=", 0.98, "Playable A+V rate >= 98%"),
    ("update_success_rate", ">=", 0.95, "yt-dlp update success >= 95%"),
    ("block_signal_rate", "<=", 0.01, "HTTP 429/403 share <= 1% at default preset"),
    ("subtitle_embed_rate", ">=", 0.90, "Subtitles embedded when available >= 90%"),
    ("ytdlp_fresh_session_rate", ">=", 0.95, "Sessions on yt-dlp <= 7 days old >= 95%"),
    ("sniffer_capture_rate", ">=", 0.80, "Sniffer played->captured >= 80% when invoked"),
]


def go_no_go(metrics: Dict[str, Any]) -> List[Dict[str, Any]]:
    rows = []
    for key, op, threshold, label in GO_NO_GO:
        value = metrics.get(key)
        if value is None:
            verdict = "NO DATA"
        elif op == "<=":
            verdict = "PASS" if value <= threshold else "FAIL"
        else:
            verdict = "PASS" if value >= threshold else "FAIL"
        rows.append(
            {
                "gate": label,
                "metric": key,
                "value": value,
                "op": op,
                "threshold": threshold,
                "verdict": verdict,
            }
        )
    return rows
