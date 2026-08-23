"""Local UI server: the "html" launch surface.

Security posture for a localhost server that can write files:

* bound to 127.0.0.1 only;
* a per-run token is injected into the page and required on every /api call,
  so another site in the user's browser cannot drive the downloader;
* the Host header must be loopback, which blocks DNS-rebinding.

The UI is one static HTML file plus JSON endpoints. No build step, no bundler,
and it degrades to a plain file:// demo page if the server is not running.
"""

from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .app import App
from .config import Config
from .drm import is_license_url
from .errors import VidpipeError
from .reveal import reveal_path

UI_DIR = Path(__file__).resolve().parent / "ui"
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}


class UiServer:
    def __init__(self, app: App, host: str = "127.0.0.1", port: Optional[int] = None) -> None:
        self.app = app
        self.host = host
        self.port = app.cfg.server_port if port is None else port
        self.token = secrets.token_urlsafe(24)
        # Separate, short-lived pairing secret for the unpacked Chrome
        # extension.  It cannot use the UI token and must be re-paired after a
        # server restart, which prevents a random web page from queueing jobs.
        self.extension_code = secrets.token_urlsafe(9)
        self.httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return "http" + "://" + f"{self.host}:{self.port}/?token={self.token}"

    def serve_forever(self, open_browser: bool = True) -> None:
        self.start()
        if open_browser:
            try:
                webbrowser.open(self.url)
            except Exception:  # noqa: BLE001 - headless boxes have no browser
                pass
        assert self._thread is not None
        try:
            while self._thread.is_alive():
                self._thread.join(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def start(self) -> "UiServer":
        handler = build_handler(self)
        self.httpd = ThreadingHTTPServer((self.host, self.port), handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(
            target=self.httpd.serve_forever, name="vidpipe-http", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None
        self.app.shutdown()


def build_handler(server: "UiServer"):  # noqa: C901 - one small router
    app = server.app

    class Handler(BaseHTTPRequestHandler):
        server_version = "vidpipe"
        protocol_version = "HTTP/1.1"

        # ---- plumbing ------------------------------------------------
        def log_message(self, fmt: str, *args: Any) -> None:  # keep the console clean
            return

        def _host_ok(self) -> bool:
            # IPv6 literals must be unwrapped before the port is stripped:
            # "[::1]:8677".split(":")[0] is "[", so the loopback entry in
            # ALLOWED_HOSTS was unreachable and valid requests got 403.
            raw = (self.headers.get("Host") or "").strip()
            if not raw:
                return True
            if raw.startswith("["):
                host = raw.partition("]")[0].lstrip("[")
            else:
                host = raw.split(":")[0]
            return host in ALLOWED_HOSTS

        def _authed(self, query: Dict[str, list]) -> bool:
            supplied = self.headers.get("X-Vidpipe-Token") or (query.get("token") or [""])[0]
            return secrets.compare_digest(supplied or "", server.token)

        def _send(self, status: int, body: bytes, content_type: str,
                  extra: Optional[Dict[str, str]] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _json(self, status: int, payload: Any,
                  extra: Optional[Dict[str, str]] = None) -> None:
            self._send(status, json.dumps(payload, default=str).encode("utf-8"),
                       "application/json", extra)

        def _extension_authed(self) -> bool:
            supplied = self.headers.get("X-Vidpipe-Extension") or ""
            return secrets.compare_digest(supplied, server.extension_code)

        def _extension_cors(self) -> Dict[str, str]:
            origin = self.headers.get("Origin") or ""
            headers = {
                "Access-Control-Allow-Headers": "Content-Type, X-Vidpipe-Extension",
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Vary": "Origin",
            }
            if origin.startswith("chrome-extension://"):
                headers["Access-Control-Allow-Origin"] = origin
            return headers

        def _body(self) -> Dict[str, Any]:
            # A truncated or hand-crafted header must not raise inside the
            # handler, which would answer nothing at all.
            length = _int_arg(self.headers.get("Content-Length") or 0, 0, 0, 32 * 1024 * 1024)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length).decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}

        # ---- routes --------------------------------------------------
        def do_OPTIONS(self) -> None:  # noqa: N802
            if not self._host_ok():
                self._json(403, {"error": "bad host"})
                return
            route = (urlparse(self.path).path.rstrip("/") or "/")
            if route.startswith("/api/extension/"):
                self._send(204, b"", "text/plain", self._extension_cors())
                return
            self._json(404, {"error": "not found"})

        def _guard(self, handler: Any) -> None:
            """Answer every request, even a failing one.

            BaseHTTPRequestHandler does not catch exceptions raised by
            do_GET/do_POST: it prints a traceback and drops the socket without
            a status line, so the UI just sees a dead connection.
            """
            try:
                handler()
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:  # noqa: BLE001 - report, never drop the socket
                try:
                    self._json(500, {"error": "internal",
                                     "detail": f"{type(exc).__name__}: {exc}"[:300]})
                except Exception:  # noqa: BLE001 - client already gone
                    pass

        def do_GET(self) -> None:  # noqa: N802
            self._guard(self._route_get)

        def do_POST(self) -> None:  # noqa: N802
            self._guard(self._route_post)

        def _route_get(self) -> None:
            if not self._host_ok():
                self._json(403, {"error": "bad host"})
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            route = parsed.path.rstrip("/") or "/"

            if route == "/":
                self._serve_ui()
                return
            if route == "/api/health":
                self._json(200, {"ok": True, "version": _version()})
                return
            if route == "/api/extension/health":
                extra = self._extension_cors()
                if not self._extension_authed():
                    self._json(401, {"error": "bad extension pairing code"}, extra)
                    return
                self._json(200, {"ok": True, "version": _version(),
                                 "bridge": "chrome_extension"}, extra)
                return
            if route.startswith("/api/extension/jobs/"):
                extra = self._extension_cors()
                if not self._extension_authed():
                    self._json(401, {"error": "bad extension pairing code"}, extra)
                    return
                job_id = route.split("/")[4]
                job = app.store.get(job_id)
                if not job:
                    self._json(404, {"error": "job not found"}, extra)
                    return
                result = job.get("result") or {}
                self._json(200, {
                    "id": job["id"], "status": job["status"],
                    "level": job.get("level") or result.get("level"),
                    "path": job.get("path") or result.get("path"),
                    "error": result.get("error"),
                }, extra)
                return
            if not self._authed(query):
                self._json(401, {"error": "missing or bad token"})
                return
            if route == "/api/state":
                self._json(200, app.state())
                return
            if route == "/api/jobs":
                limit = _int_arg((query.get("limit") or [50])[0], 50, 1, 500)
                self._json(200, {"jobs": app.store.list_jobs(limit=limit)})
                return
            if route == "/api/doctor":
                self._json(200, app.pipeline().doctor())
                return
            if route == "/api/config":
                self._json(200, app.cfg.to_dict())
                return
            if route == "/api/events":
                since = _int_arg((query.get("since") or [0])[0], 0, 0, 2 ** 62)
                # EventSource replays from Last-Event-ID after a reconnect;
                # honouring it stops the whole backlog being re-delivered.
                resume = _int_arg(self.headers.get("Last-Event-ID") or 0, 0, 0, 2 ** 62)
                self._stream_events(max(since, resume))
                return
            self._json(404, {"error": "not found"})

        def _route_post(self) -> None:
            if not self._host_ok():
                self._json(403, {"error": "bad host"})
                return
            parsed = urlparse(self.path)
            query = parse_qs(parsed.query)
            route = parsed.path.rstrip("/") or "/"
            if route.startswith("/api/extension/"):
                extra = self._extension_cors()
                if not self._extension_authed():
                    self._json(401, {"error": "bad extension pairing code"}, extra)
                    return
                body = self._body()
                if route == "/api/extension/jobs":
                    status, payload = _submit_extension_job(app, body)
                    self._json(status, payload, extra)
                    return
                self._json(404, {"error": "not found"}, extra)
                return
            if not self._authed(query):
                self._json(401, {"error": "missing or bad token"})
                return
            body = self._body()

            if route == "/api/jobs":
                url = (body.get("url") or "").strip()
                if not url.lower().startswith(("http://", "https://")):
                    self._json(400, {"error": "a http(s) URL is required"})
                    return
                options: Dict[str, Any] = {}
                if body.get("only_level"):
                    options["only_level"] = _int_arg(body["only_level"], 1, 1, 3)
                if isinstance(body.get("config"), dict):
                    options["config"] = body["config"]
                job = app.runner.submit(url, options)
                self._json(201, job)
                return
            if route.startswith("/api/jobs/") and route.endswith("/cancel"):
                job_id = route.split("/")[3]
                self._json(200, {"cancelled": app.runner.cancel(job_id)})
                return
            if route.startswith("/api/jobs/") and route.endswith("/retry"):
                job_id = route.split("/")[3]
                self._json(200, {"requeued": app.runner.retry(job_id)})
                return
            if route.startswith("/api/jobs/") and route.endswith("/open"):
                job_id = route.split("/")[3]
                status, payload = _open_job_result(app, job_id, body)
                self._json(status, payload)
                return
            if route == "/api/output/open":
                status, payload = _open_output_dir(app)
                self._json(status, payload)
                return
            if route == "/api/config":
                updated = _apply_config(app, body)
                self._json(200, {"config": updated.to_dict(), "warnings": app.warnings})
                return
            if route == "/api/update":
                self._json(200, app.manager.maybe_update(
                    busy=app.runner.active_count, force=bool(body.get("force", True))
                ))
                return
            if route == "/api/queue/clear":
                self._json(200, {"removed": app.store.clear_finished()})
                return
            self._json(404, {"error": "not found"})

        # ---- helpers -------------------------------------------------
        def _serve_ui(self) -> None:
            index = UI_DIR / "index.html"
            if not index.is_file():
                self._send(500, b"UI file missing", "text/plain; charset=utf-8")
                return
            html = index.read_text(encoding="utf-8")
            html = html.replace("__VIDPIPE_TOKEN__", server.token)
            html = html.replace("__VIDPIPE_EXTENSION_CODE__", server.extension_code)
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

        def _stream_events(self, since: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            try:
                for event in app.events.stream(since=since, heartbeat=15.0):
                    # EventBus stamps "seq", never "id": the old lookup made
                    # every SSE frame "id: 0", so no client could resume.
                    chunk = f"id: {event.get('seq', 0)}\ndata: {json.dumps(event, default=str)}\n\n"
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    return Handler


def _int_arg(raw: Any, default: int, low: int, high: int) -> int:
    """Clamp a client-supplied integer instead of raising in the handler.

    Every /api parameter that reaches int() comes from a browser, so a
    non-numeric value must degrade to a safe default.
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


def _apply_config(app: App, body: Dict[str, Any]) -> Config:
    from .config import normalize_config_input
    from .queue import deep_merge

    preset = body.pop("preset", None)
    if preset:
        app.cfg.apply_preset(str(preset))
    # The UI is handed the flat `summary()` shape, so it must be allowed to
    # post that shape back. Without this, {"container": "mp4"} landed on the
    # Config object, which has no such attribute, and was dropped in silence:
    # the request returned 200 and the next refresh showed "mkv" again.
    body, unrecognised = normalize_config_input(body)
    if body:
        merged = deep_merge(app.cfg.to_dict(), body)
        new_cfg = Config.from_dict(merged, clamp=False)
        app.warnings = new_cfg.clamp()
        app.cfg.__dict__.update(new_cfg.__dict__)
    else:
        app.warnings = app.cfg.clamp()
    if unrecognised:
        # Never claim a setting was saved when nothing knew what it meant.
        app.warnings = list(app.warnings) + [
            "not a known setting, so it was not saved: "
            + ", ".join(sorted(unrecognised)[:5])
        ]
    app.cfg.save()
    app.runner.cfg = app.cfg
    app.events.publish("config", config=app.cfg.summary(), warnings=app.warnings)
    return app.cfg


def _submit_extension_job(app: App, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Validate a capture without accepting browser credentials or headers."""
    page_url = str(body.get("page_url") or "").strip()[:4096]
    if not page_url.lower().startswith(("http://", "https://")):
        return 400, {"error": "a http(s) page_url is required"}

    raw_candidates = body.get("candidates")
    if not isinstance(raw_candidates, list):
        return 400, {"error": "candidates must be a list"}
    candidates = []
    drm_signals = [str(item)[:300] for item in (body.get("drm_signals") or [])[:10]]
    for item in raw_candidates[:50]:
        if not isinstance(item, dict):
            continue
        target = str(item.get("url") or "").strip()[:8192]
        if not target.lower().startswith(("http://", "https://")):
            continue
        if is_license_url(target):
            drm_signals.append(f"license request: {target[:300]}")
            continue
        kind = item.get("kind") if item.get("kind") in {"hls", "dash", "progressive"} else None
        try:
            size = max(0, int(item.get("size") or 0))
        except (TypeError, ValueError):
            size = 0
        candidates.append({
            "url": target,
            "mime": str(item.get("mime") or "")[:200].lower(),
            "size": size,
            "kind": kind,
        })

    if drm_signals:
        app.telemetry.event("drm_abort", level=3, source="chrome_extension",
                            evidence=drm_signals[0])
        return 403, {
            "error": "DRM_PROTECTED",
            "user_message": "The extension detected DRM or a licence request. Nothing was queued.",
        }
    if not candidates:
        return 400, {"error": "no clear media candidates were captured"}

    capture = {
        "source": "chrome_extension",
        "page_url": page_url,
        "title": str(body.get("title") or "")[:300],
        "candidates": candidates,
        "drm_signals": [],
    }
    options = {
        "only_level": 3,
        "config": {"sniffer": {"enabled": True}, "pipeline": {"order": [3]}},
        "capture": capture,
    }
    job = app.runner.submit(page_url, options)
    app.telemetry.event("extension_capture_received", job=job.get("id"),
                        candidates=len(candidates))
    return 201, job


def _output_dir(app: App) -> Path:
    return Path(app.cfg.output_path()).resolve()


def _open_job_result(app: App, job_id: str, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Open a finished job's file, or reveal it in the file manager.

    The resolved path must stay inside the configured output folder: this
    endpoint spawns a process, so it may never follow a stored path that
    points elsewhere on disk.
    """
    job = app.store.get(str(job_id))
    if not job:
        return 404, {"error": "job not found"}
    raw = job.get("path") or (job.get("result") or {}).get("path")
    if job.get("status") != "done" or not raw:
        return 409, {"error": "no finished file",
                     "user_message": "Only a finished download can be opened."}
    resolved = Path(str(raw)).resolve()
    try:
        resolved.relative_to(_output_dir(app))
    except ValueError:
        return 403, {"error": "outside the output folder"}
    if not resolved.is_file():
        return 404, {"error": "file is gone",
                     "user_message": "The file was moved or deleted after the download."}
    select = str(body.get("target") or "folder") != "file"
    try:
        reveal_path(resolved, select=select)
    except VidpipeError as exc:
        return 500, {"error": exc.code, "user_message": exc.user_message}
    return 200, {"opened": str(resolved), "target": "folder" if select else "file"}


def _open_output_dir(app: App) -> Tuple[int, Dict[str, Any]]:
    out = _output_dir(app)
    try:
        out.mkdir(parents=True, exist_ok=True)
        reveal_path(out, select=False)
    except VidpipeError as exc:
        return 500, {"error": exc.code, "user_message": exc.user_message}
    except OSError as exc:
        return 500, {"error": "could not open the output folder", "detail": str(exc)[:300]}
    return 200, {"opened": str(out)}


def _version() -> str:
    from . import __version__

    return __version__
