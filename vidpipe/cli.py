"""Command line interface. The CLI is the reference implementation.

The GUI is a skin over the same `App`; anything the GUI can do is reachable
here, which is what keeps "breaking the CLI for the GUI" from happening.

Exit codes (stable, scriptable):
  0  success
  1  failed (no media, network, mux)
  2  refused on purpose (DRM / paid content)
  3  environment problem (missing ffmpeg or yt-dlp)
  4  cancelled by the user
"""

from __future__ import annotations

import argparse
import json
import queue as queue_mod
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import __version__, APP_TITLE
from .app import App
from .config import (
    HARD_WORKER_CEILING, PRESETS, PRESET_DESCRIPTIONS, QUALITY_HEIGHTS,
    SAFE_WORKER_CEILING, Config, config_path, state_dir,
)
from .errors import DrmProtectedError, PaywallError, ToolMissingError, VidpipeError
from .telemetry import Telemetry, aggregate, go_no_go

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_ENV, EXIT_CANCELLED = 0, 1, 2, 3, 4
REFUSED_CODES = {"DRM_PROTECTED", "AUTH_REQUIRED"}


def human_bytes(value: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024 or unit == "TB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def human_time(seconds: Optional[float]) -> str:
    if seconds is None:
        return "--"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m{seconds % 60:02d}s"


# --------------------------------------------------------------------------
# argument wiring
# --------------------------------------------------------------------------
def add_job_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--preset", choices=sorted(PRESETS), help="speed/safety profile")
    parser.add_argument("--output", help="output folder")
    parser.add_argument("--workers", type=int, help="parallel segment workers")
    parser.add_argument("--rate-limit", type=float, dest="rate_limit",
                        help="max requests per second (own-side throttle)")
    parser.add_argument("--max-bytes-per-second", type=int, dest="max_bps",
                        help="bandwidth cap in bytes/s (0 = unlimited)")
    parser.add_argument("--quality", choices=sorted(QUALITY_HEIGHTS), help="max height, or audio")
    parser.add_argument("--container", choices=("mkv", "mp4"), help="output container")
    parser.add_argument("--subs", dest="subs", action="store_true", default=None,
                        help="fetch subtitles (default on)")
    parser.add_argument("--no-subs", dest="subs", action="store_false")
    parser.add_argument("--sub-langs", dest="sub_langs", help="comma separated language priority")
    parser.add_argument("--chapters", dest="chapters", action="store_true", default=None,
                        help="embed chapters (default on)")
    parser.add_argument("--no-chapters", dest="chapters", action="store_false")
    parser.add_argument("--only-level", type=int, choices=(1, 2, 3), dest="only_level",
                        help="force a single level instead of the fallback chain")
    parser.add_argument("--allow-sniffer", action="store_true",
                        help="enable Level 3 browser capture (off by default)")
    parser.add_argument("--headed", action="store_true", help="show the Level 3 browser window")
    parser.add_argument("--no-strict-av", dest="strict_av", action="store_false", default=None,
                        help="deliver a file even if the audio track is missing")
    parser.add_argument("--i-accept-ban-risk", dest="accept_risk", action="store_true",
                        help=f"allow more than {SAFE_WORKER_CEILING} workers")
    parser.add_argument("--no-update-check", dest="update_check", action="store_false",
                        default=None, help="skip the yt-dlp version check")
    parser.add_argument("--keep-workdir", action="store_true", help="keep intermediate files")


def config_from_args(args: argparse.Namespace) -> Config:
    cfg = Config.load()
    if getattr(args, "preset", None):
        cfg.apply_preset(args.preset)
    if getattr(args, "output", None):
        cfg.output_dir = args.output
    if getattr(args, "accept_risk", False):
        cfg.network.acknowledged_risk = True
    if getattr(args, "workers", None):
        cfg.network.workers = args.workers
    if getattr(args, "rate_limit", None):
        cfg.network.requests_per_second = args.rate_limit
    if getattr(args, "max_bps", None) is not None:
        cfg.network.max_bytes_per_second = args.max_bps
    if getattr(args, "quality", None):
        cfg.quality = args.quality
    if getattr(args, "container", None):
        cfg.mux.container = args.container
    if getattr(args, "subs", None) is not None:
        cfg.subtitles.enabled = bool(args.subs)
    if getattr(args, "sub_langs", None):
        cfg.subtitles.languages = [item.strip() for item in args.sub_langs.split(",") if item.strip()]
    if getattr(args, "chapters", None) is not None:
        cfg.subtitles.chapters = bool(args.chapters)
    if getattr(args, "allow_sniffer", False):
        cfg.sniffer.enabled = True
        if 3 not in cfg.pipeline.order:
            cfg.pipeline.order = [*cfg.pipeline.order, 3]
    if getattr(args, "headed", False):
        cfg.sniffer.headless = False
    if getattr(args, "strict_av", None) is not None:
        cfg.mux.strict_av = bool(args.strict_av)
    if getattr(args, "keep_workdir", False):
        cfg.pipeline.keep_workdir = True
    if getattr(args, "update_check", None) is not None:
        cfg.update.check_on_launch = bool(args.update_check)
    return cfg


# --------------------------------------------------------------------------
# progress printing
# --------------------------------------------------------------------------
class ProgressPrinter:
    """Live "X workers, Y B/s" line plus the pipeline status trail."""

    def __init__(self, app: App, quiet: bool = False) -> None:
        self.app = app
        self.quiet = quiet
        self.queue = app.events.subscribe()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, name="vidpipe-progress", daemon=True)
        self.last_line = ""

    def __enter__(self) -> "ProgressPrinter":
        if not self.quiet:
            self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop.set()
        if not self.quiet:
            self.thread.join(timeout=1.0)
            self._clear()
        self.app.events.unsubscribe(self.queue)

    def _clear(self) -> None:
        if self.last_line:
            sys.stderr.write("\r" + " " * len(self.last_line) + "\r")
            sys.stderr.flush()
            self.last_line = ""

    def _write(self, text: str) -> None:
        self._clear()
        sys.stderr.write(text + "\n")
        sys.stderr.flush()

    def _loop(self) -> None:
        workers = self.app.cfg.network.workers
        while not self.stop.is_set():
            try:
                event = self.queue.get(timeout=0.3)
            except queue_mod.Empty:
                continue
            kind = event.get("type")
            if kind == "job_plan":
                self._write(f"Plan: level order {' -> '.join(str(x) for x in event['order'])}"
                            f"  preset={event.get('preset')}  workers={event.get('workers')}")
            elif kind == "level_start":
                self._write(f"Level {event.get('level')}: {event.get('detail', '')}")
            elif kind == "status":
                self._write(f"  {event.get('message')}")
            elif kind == "warning":
                self._write(f"  ! {event.get('message')}")
            elif kind == "update":
                self._write(f"  {event.get('message')}")
            elif kind in ("progress", "segment_progress"):
                speed = event.get("speed") or 0
                if kind == "segment_progress":
                    line = (f"  {event.get('track','')} {event.get('done')}/{event.get('total')} "
                            f"segments  {human_bytes(event.get('bytes') or 0)}  "
                            f"{human_bytes(speed)}/s  {workers} workers  eta {human_time(event.get('eta'))}")
                else:
                    percent = event.get("percent")
                    line = (f"  {percent if percent is not None else '--'}%  "
                            f"{human_bytes(event.get('bytes') or 0)}  {human_bytes(speed)}/s  "
                            f"eta {human_time(event.get('eta'))}")
                self._clear()
                sys.stderr.write("\r" + line)
                sys.stderr.flush()
                self.last_line = line


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------
def cmd_get(args: argparse.Namespace) -> int:
    cfg = config_from_args(args)
    app = App(cfg)
    warnings = app.warnings
    app.note_session()
    if cfg.update.check_on_launch:
        app.check_update_async()
    if warnings and not args.json:
        for warning in warnings:
            print(f"! {warning}", file=sys.stderr)

    results: List[Dict[str, Any]] = []
    exit_code = EXIT_OK
    pipeline = app.pipeline(cfg)
    with ProgressPrinter(app, quiet=args.json or args.quiet):
        for url in args.urls:
            try:
                result = pipeline.run(url, only_level=args.only_level)
            except ToolMissingError as exc:
                print(f"{exc.user_message}\n  Fix: {exc.remediation}", file=sys.stderr)
                return EXIT_ENV
            payload = result.to_dict()
            results.append(payload)
            if result.status == "ok":
                if not args.json:
                    print(f"\u2713 {result.path}")
                    probe = result.probe or {}
                    print(f"  level {result.level} \u00b7 {probe.get('video_codec', '?')}"
                          f"/{probe.get('audio_codec', 'no audio')}"
                          f" \u00b7 {probe.get('height', '?')}p"
                          f" \u00b7 subtitles {'embedded' if result.subs_embedded else 'none'}"
                          f" \u00b7 {human_time(result.seconds)}")
            else:
                error = result.error or {}
                code = error.get("code", "UNKNOWN")
                if not args.json:
                    print(f"\u2717 {url}\n  {error.get('user_message')}", file=sys.stderr)
                    if error.get("remediation"):
                        print(f"  Fix: {error['remediation']}", file=sys.stderr)
                    print("  Why this level:", file=sys.stderr)
                    for attempt in result.attempts:
                        print(f"    L{attempt.level} {attempt.name}: {attempt.status}"
                              f" - {attempt.reason}", file=sys.stderr)
                if result.status == "cancelled":
                    exit_code = EXIT_CANCELLED
                elif code in REFUSED_CODES:
                    exit_code = EXIT_REFUSED
                else:
                    exit_code = exit_code or EXIT_FAIL
                    exit_code = EXIT_FAIL if exit_code == EXIT_OK else exit_code
    app.shutdown()
    if args.json:
        print(json.dumps({"results": results, "warnings": warnings}, indent=2, default=str))
    return exit_code


def cmd_queue(args: argparse.Namespace) -> int:
    cfg = config_from_args(args)
    app = App(cfg)
    action = args.queue_action
    if action == "add":
        options: Dict[str, Any] = {}
        if args.only_level:
            options["only_level"] = args.only_level
        jobs = [app.runner.submit(url, options) for url in args.urls]
        print(json.dumps(jobs, indent=2) if args.json else
              "\n".join(f"queued {job['id']}  {job['url']}" for job in jobs))
        return EXIT_OK
    if action == "list":
        jobs = app.store.list_jobs(limit=args.limit)
        if args.json:
            print(json.dumps(jobs, indent=2, default=str))
        else:
            if not jobs:
                print("queue is empty")
            for job in jobs:
                error = (job.get("result") or {}).get("error") or {}
                suffix = f"  {error.get('code')}" if error else (f"  {job.get('path') or ''}")
                print(f"{job['id']}  {job['status']:<9} L{job.get('level') or '-'}  "
                      f"{job['url'][:60]}{suffix}")
        return EXIT_OK
    if action == "cancel":
        print("cancelled" if app.runner.cancel(args.job_id) else "not cancellable")
        return EXIT_OK
    if action == "retry":
        print("requeued" if app.runner.retry(args.job_id) else "not found")
        return EXIT_OK
    if action == "clear":
        print(f"removed {app.store.clear_finished()} finished job(s)")
        return EXIT_OK
    if action == "run":
        app.start()
        print(f"running queue with {cfg.pipeline.max_job_concurrency} job worker(s); Ctrl-C to stop")
        code = EXIT_OK
        try:
            with ProgressPrinter(app, quiet=args.json):
                while True:
                    counts = app.store.counts()
                    if not counts.get("pending") and not app.runner.active_count():
                        if not args.watch:
                            break
                    time.sleep(0.5)
        except KeyboardInterrupt:
            code = EXIT_CANCELLED
        finally:
            app.shutdown()
        counts = app.store.counts()
        print(json.dumps(counts, indent=2) if args.json else f"queue: {counts}")
        return code
    return EXIT_FAIL


def cmd_gui(args: argparse.Namespace) -> int:
    from .server import UiServer

    cfg = config_from_args(args)
    if args.port:
        cfg.server_port = args.port
    app = App(cfg)
    app.start()
    server = UiServer(app, port=cfg.server_port)
    print(f"{APP_TITLE} UI: {server.url}")
    print("Keep this window open. Ctrl-C to stop.")
    server.serve_forever(open_browser=cfg.open_browser and not args.no_browser)
    return EXIT_OK


def cmd_update(args: argparse.Namespace) -> int:
    cfg = config_from_args(args)
    app = App(cfg)
    manager = app.manager
    if args.status:
        state = manager.state().to_dict()
        print(json.dumps(state, indent=2) if args.json else
              f"yt-dlp {state['version']} ({state['source']}), "
              f"{state['age_days'] if state['age_days'] is not None else '?'} days old\n"
              f"  path: {state['path']}\n  rollback target: {state['previous_version'] or 'none'}")
        return EXIT_OK
    if args.rollback:
        try:
            result = manager.rollback()
        except VidpipeError as exc:
            print(exc.user_message, file=sys.stderr)
            return EXIT_FAIL
    elif args.check:
        try:
            latest = manager.latest_version()
            current = manager.state()
            result = {"status": "available" if latest != current.version else "up_to_date",
                      "latest": latest, "current": current.version}
        except Exception as exc:  # noqa: BLE001
            result = {"status": "offline", "detail": str(exc)[:200]}
    else:
        result = manager.maybe_update(busy=app.runner.active_count, force=True)
    print(json.dumps(result, indent=2) if args.json else
          " ".join(f"{key}={value}" for key, value in result.items()))
    return EXIT_OK if result.get("status") in (
        "updated", "up_to_date", "rolled_back", "available", "offline", "deferred", "disabled"
    ) else EXIT_FAIL


def cmd_why(args: argparse.Namespace) -> int:
    """Explain a refusal with evidence. Runs detectors only; downloads nothing."""
    from .explain import explain, render_text

    report = explain(args.url)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_text(report))
    return EXIT_REFUSED if report["blocked"] else EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = config_from_args(args)
    app = App(cfg)
    report = app.pipeline().doctor()
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for check in report["checks"]:
            mark = "\u2713" if check["ok"] else "\u2717"
            print(f"{mark} {check['name']}: {check['detail']}")
            if check.get("fix") and not check["ok"]:
                print(f"    Fix: {check['fix']}")
        for warning in report.get("warnings", []):
            print(f"! {warning}")
        print(f"\nconfig: {config_path()}")
        print(f"state:  {state_dir()}")
        print(f"output: {cfg.output_path()}")
    return EXIT_OK if report["ok"] else EXIT_ENV


def cmd_metrics(args: argparse.Namespace) -> int:
    path = Path(args.file) if args.file else state_dir() / "telemetry.jsonl"
    if not path.is_file():
        print(f"no telemetry at {path}", file=sys.stderr)
        return EXIT_FAIL
    metrics = aggregate(Telemetry.read(path))
    gates = go_no_go(metrics)
    if args.json:
        print(json.dumps({"metrics": metrics, "go_no_go": gates}, indent=2, default=str))
        return EXIT_OK
    print(f"telemetry: {path}  ({metrics.get('events', 0)} events, "
          f"{metrics.get('sessions', 0)} session(s))")
    for key, value in sorted(metrics.items()):
        if key in ("events", "sessions"):
            continue
        if isinstance(value, dict):
            print(f"  {key}: " + ", ".join(f"{k}={v}" for k, v in sorted(value.items())))
        else:
            print(f"  {key}: {value}")
    if args.go_no_go:
        print("\nGo/No-Go")
        for gate in gates:
            state = {True: "PASS", False: "FAIL", None: "NO DATA"}[gate["pass"]]
            print(f"  [{state:>7}] {gate['name']}: {gate['detail']}")
        failed = [gate for gate in gates if gate["pass"] is False]
        return EXIT_FAIL if failed else EXIT_OK
    return EXIT_OK


def cmd_config(args: argparse.Namespace) -> int:
    cfg = Config.load()
    if args.preset:
        cfg.apply_preset(args.preset)
    changed = False
    for assignment in args.set or []:
        if "=" not in assignment:
            print(f"bad --set {assignment!r}, expected key=value", file=sys.stderr)
            return EXIT_FAIL
        key, raw = assignment.split("=", 1)
        data = cfg.to_dict()
        node: Any = data
        parts = key.split(".")
        for part in parts[:-1]:
            if part not in node or not isinstance(node[part], dict):
                print(f"unknown config section {part!r}", file=sys.stderr)
                return EXIT_FAIL
            node = node[part]
        if parts[-1] not in node:
            print(f"unknown config key {key!r}", file=sys.stderr)
            return EXIT_FAIL
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            value = raw
        node[parts[-1]] = value
        cfg = Config.from_dict(data)
        changed = True
    warnings = cfg.clamp()
    if args.preset or changed:
        cfg.save()
    if args.json:
        print(json.dumps({"config": cfg.to_dict(), "warnings": warnings,
                          "path": str(config_path())}, indent=2))
        return EXIT_OK
    print(f"config file: {config_path()}")
    print(json.dumps(cfg.to_dict(), indent=2))
    for warning in warnings:
        print(f"! {warning}")
    if args.presets:
        print("\npresets:")
        for name, description in PRESET_DESCRIPTIONS.items():
            print(f"  {name:<11} {description}")
    return EXIT_OK


def cmd_selftest(args: argparse.Namespace) -> int:
    from .selftest import run_selftest

    report = run_selftest(keep=args.keep, only=args.only)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        for check in report["checks"]:
            mark = "\u2713" if check["ok"] else "\u2717"
            print(f"{mark} {check['name']}: {check['detail']}")
        print(f"\n{report['passed']}/{report['total']} checks passed "
              f"in {report['seconds']}s")
    return EXIT_OK if report["ok"] else EXIT_FAIL


# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vidpipe",
        description=f"{APP_TITLE} {__version__} - yt-dlp wrapper with guaranteed audio, "
                    "subtitles and own-side throttling. No DRM circumvention.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_TITLE} {__version__}")
    parser.add_argument("--json", action="store_true", help="machine readable output")
    parser.add_argument("--quiet", action="store_true", help="no progress output")
    subparsers = parser.add_subparsers(dest="command", required=True)

    get_parser = subparsers.add_parser("get", help="download one or more URLs now")
    get_parser.add_argument("urls", nargs="+")
    add_job_flags(get_parser)
    get_parser.set_defaults(func=cmd_get)

    queue_parser = subparsers.add_parser("queue", help="durable job queue")
    queue_sub = queue_parser.add_subparsers(dest="queue_action", required=True)
    add_cmd = queue_sub.add_parser("add")
    add_cmd.add_argument("urls", nargs="+")
    add_job_flags(add_cmd)
    list_cmd = queue_sub.add_parser("list")
    list_cmd.add_argument("--limit", type=int, default=30)
    cancel_cmd = queue_sub.add_parser("cancel")
    cancel_cmd.add_argument("job_id")
    retry_cmd = queue_sub.add_parser("retry")
    retry_cmd.add_argument("job_id")
    queue_sub.add_parser("clear")
    run_cmd = queue_sub.add_parser("run", help="process queued jobs")
    run_cmd.add_argument("--watch", action="store_true", help="keep running when the queue empties")
    add_job_flags(run_cmd)
    queue_parser.set_defaults(func=cmd_queue)

    gui_parser = subparsers.add_parser("gui", help="start the local web UI")
    gui_parser.add_argument("--port", type=int)
    gui_parser.add_argument("--no-browser", action="store_true")
    add_job_flags(gui_parser)
    gui_parser.set_defaults(func=cmd_gui)

    update_parser = subparsers.add_parser("update", help="manage the yt-dlp engine")
    update_parser.add_argument("--check", action="store_true", help="only report the latest version")
    update_parser.add_argument("--now", action="store_true", help="install the latest version")
    update_parser.add_argument("--rollback", action="store_true", help="go back one version")
    update_parser.add_argument("--status", action="store_true", help="show the installed version")
    update_parser.set_defaults(func=cmd_update)

    why_parser = subparsers.add_parser(
        "why",
        help="explain why a URL is refused, with evidence (downloads nothing)",
        description="Runs only the DRM/paywall detectors against a URL and prints "
                    "every check with the literal evidence behind its verdict. Use this "
                    "to tell a real protected stream from a detector false positive.",
    )
    why_parser.add_argument("url")
    why_parser.set_defaults(func=cmd_why)

    doctor_parser = subparsers.add_parser("doctor", help="check the environment")
    doctor_parser.set_defaults(func=cmd_doctor)

    metrics_parser = subparsers.add_parser("metrics", help="local telemetry report")
    metrics_parser.add_argument("--file", help="telemetry jsonl path")
    metrics_parser.add_argument("--go-no-go", action="store_true", dest="go_no_go",
                                help="evaluate the release gates")
    metrics_parser.set_defaults(func=cmd_metrics)

    config_parser = subparsers.add_parser("config", help="show or change settings")
    config_parser.add_argument("--set", action="append", metavar="KEY=VALUE",
                               help="e.g. --set network.workers=6")
    config_parser.add_argument("--preset", choices=sorted(PRESETS))
    config_parser.add_argument("--presets", action="store_true", help="list presets")
    config_parser.set_defaults(func=cmd_config)

    selftest_parser = subparsers.add_parser(
        "selftest", help="offline end-to-end test with locally generated streams"
    )
    selftest_parser.add_argument("--keep", action="store_true", help="keep the fixture folder")
    selftest_parser.add_argument("--only", help="run a single check by name")
    selftest_parser.set_defaults(func=cmd_selftest)
    return parser


def _never_crash_on_printing() -> None:
    """A title we cannot print must not become the reason a run fails.

    The Windows console is cp866/cp1251 by default, so printing a Cyrillic or
    emoji title into it raises UnicodeEncodeError - the mirror image of the
    decode failure - and would turn a finished download into a traceback.
    A replacement character is ugly; a lost download is worse. The .bat
    launcher switches the console to UTF-8 and makes this unnecessary, but the
    built .exe can be started without it.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except (AttributeError, OSError, ValueError):
            pass


def main(argv: Optional[List[str]] = None) -> int:
    _never_crash_on_printing()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return EXIT_CANCELLED
    except (DrmProtectedError, PaywallError) as exc:
        print(f"{exc.user_message}\n  {exc.remediation}", file=sys.stderr)
        return EXIT_REFUSED
    except ToolMissingError as exc:
        print(f"{exc.user_message}\n  Fix: {exc.remediation}", file=sys.stderr)
        return EXIT_ENV
    except VidpipeError as exc:
        print(f"{exc.user_message}\n  {exc.remediation}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
