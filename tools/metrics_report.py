#!/usr/bin/env python3
"""Print the instrumentation table and the go/no-go verdict from local telemetry.

The design note lists success criteria (silent-file rate, yt-dlp freshness,
subtitle embed rate, sniffer capture ratio...). This script is the honest
version of that dashboard: it reports only what this machine actually did.
No corpus numbers, no invented baselines.

    python tools/metrics_report.py
    python tools/metrics_report.py --file /path/to/telemetry.jsonl --json
    python tools/metrics_report.py --go-no-go     # exit 1 if a gate fails
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vidpipe.config import state_dir  # noqa: E402
from vidpipe.telemetry import Telemetry, aggregate, go_no_go  # noqa: E402


def default_path() -> Path:
    return state_dir() / "telemetry.jsonl"


def flatten(prefix: str, value, rows: list) -> None:
    if isinstance(value, dict):
        for key in sorted(value):
            flatten(f"{prefix}.{key}" if prefix else str(key), value[key], rows)
    elif isinstance(value, list):
        rows.append((prefix, ", ".join(str(item) for item in value[:8]) or "-"))
    elif isinstance(value, float):
        rows.append((prefix, f"{value:.3f}"))
    else:
        rows.append((prefix, "-" if value is None else str(value)))


def main() -> int:
    parser = argparse.ArgumentParser(description="Vidpipe telemetry report")
    parser.add_argument("--file", type=Path, default=None, help="telemetry JSONL path")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--go-no-go", action="store_true",
                        help="exit 1 when a release gate is not met")
    args = parser.parse_args()

    path = args.file or default_path()
    if not path.exists():
        print(f"no telemetry at {path}")
        print("Run a download (or `vidpipe selftest`) first; metrics are local only.")
        return 0 if not args.go_no_go else 1

    events = list(Telemetry.read(path))
    metrics = aggregate(events)
    gates = go_no_go(metrics)

    if args.json:
        print(json.dumps({"source": str(path), "events": len(events),
                          "metrics": metrics, "gates": gates},
                         indent=2, ensure_ascii=False, default=str))
    else:
        print(f"telemetry: {path}")
        print(f"events:    {len(events)}\n")
        rows: list = []
        flatten("", metrics, rows)
        width = max((len(name) for name, _ in rows), default=10)
        for name, value in rows:
            print(f"  {name.ljust(width)}  {value}")
        if gates:
            print("\ngo / no-go")
            for gate in gates:
                name = gate.get("metric", "?")
                label = gate.get("gate", name)
                value = gate.get("value")
                op = gate.get("op", "")
                target = gate.get("threshold")
                mark = gate.get("verdict", "NO DATA")
                shown = "no data" if value is None else value
                print(f"  [{mark}] {name}: {shown} (target {op} {target})")
                if label != name:
                    print(f"         {label}")

    if args.go_no_go:
        failed = [gate for gate in gates if gate.get("verdict") == "FAIL"]
        undecided = [gate for gate in gates if gate.get("verdict") == "NO DATA"]
        if failed:
            print(f"\n{len(failed)} gate(s) failed")
            return 1
        if undecided:
            print(f"\n{len(undecided)} gate(s) have no data yet - not a pass")
            return 1
        print("\nall gates passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
