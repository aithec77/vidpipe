"""Level 3: browser capture. Opt-in, lazily launched, DRM-aborting.

Design consequences of the "always-on Chromium is bloat" anti-pattern:

* Playwright is imported inside `run()`. If you never reach Level 3, the
  dependency is never touched and RAM for Level-1 users is unchanged.
* `sniffer.enabled` defaults to False. The CLI needs `--allow-sniffer`.
* An EME (`requestMediaKeySystemAccess`) call or a license request aborts the
  job with a DRM message. We record the attempt and stop; we never satisfy it.

This path only *observes* URLs the page requests on its own. It does not
solve challenges, rotate identities beyond the configured user agent, or use
credentials.
"""

from __future__ import annotations

import os
import re
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..drm import DRM, Verdict, is_license_url
from ..errors import (
    HARD_STOP_CODES, DrmProtectedError, NoMediaFoundError, SnifferUnavailableError,
    VidpipeError,
)
from ..manifest import DASH, HLS, MediaSet, PROGRESSIVE, looks_like_manifest
from .base import LevelContext, LevelOutcome, safe_filename
from .level2_generic import Candidate, Level2Generic

EME_FLAG = "__vidpipe_eme__"
INIT_SCRIPT = f"""
(() => {{
  window.{EME_FLAG} = [];
  const original = navigator.requestMediaKeySystemAccess;
  if (original) {{
    navigator.requestMediaKeySystemAccess = function (keySystem, configs) {{
      try {{ window.{EME_FLAG}.push(String(keySystem)); }} catch (e) {{}}
      return original.apply(this, arguments);
    }};
  }}
}})();
"""
MEDIA_MIME_ALLOW = (
    "application/vnd.apple.mpegurl", "application/x-mpegurl", "application/dash+xml",
    "video/", "audio/", "application/mp4",
)

_BROWSER_COMMANDS = (
    "chromium", "chromium-browser", "google-chrome", "chrome", "msedge", "microsoft-edge",
)


def _existing_file(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    return str(path.resolve()) if path.is_file() else None


def find_browser_executable(configured: Optional[str] = None) -> Optional[str]:
    """Find a user-installed Chrome-family browser without launching it.

    Playwright is still the controller; this only prevents an unnecessary
    second Chromium download when Windows already has Chromium, Chrome or
    Edge.  An explicit config value wins, then VIDPIPE_CHROMIUM, PATH, and
    finally common Windows install locations.
    """
    for value in (configured, os.environ.get("VIDPIPE_CHROMIUM")):
        found = _existing_file(value)
        if found:
            return found

    for command in _BROWSER_COMMANDS:
        found = shutil.which(command)
        if found:
            return str(Path(found).resolve())

    roots = [
        os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("LOCALAPPDATA"),
    ]
    relatives = (
        "Chromium/Application/chrome.exe",
        "Google/Chrome/Application/chrome.exe",
        "Microsoft/Edge/Application/msedge.exe",
    )
    for root in roots:
        if not root:
            continue
        for relative in relatives:
            found = _existing_file(str(Path(root) / relative))
            if found:
                return found
    return None


def browser_capture_status(cfg: Any, playwright_factory: Optional[Any] = None) -> Dict[str, Any]:
    """Return an actionable readiness report for UI, doctor and Level 3."""
    external = find_browser_executable(getattr(cfg, "executable_path", None))
    if playwright_factory is None:
        try:
            from playwright.sync_api import sync_playwright
            playwright_factory = sync_playwright
        except Exception as exc:  # noqa: BLE001
            return {
                "ready": False,
                "bindings": False,
                "browser": external,
                "source": "system" if external else None,
                "detail": "Python Playwright bindings are not installed"
                + (f"; browser found at {external}" if external else ""),
                "fix": "Run install-browser-capture.bat, then restart Vidpipe.",
                "error": f"{type(exc).__name__}: {exc}",
            }

    managed: Optional[str] = None
    try:
        # Starting the Playwright driver (but not a browser) also detects a
        # broken PyInstaller bundle instead of failing only after a job starts.
        with playwright_factory() as playwright:
            candidate = _existing_file(playwright.chromium.executable_path)
            if candidate:
                managed = candidate
    except Exception as exc:  # noqa: BLE001
        return {
            "ready": False, "bindings": True, "browser": external,
            "source": "system" if external else None,
            "detail": "Playwright is installed, but its driver cannot start",
            "fix": "Run install-browser-capture.bat, then restart Vidpipe.",
            "error": f"{type(exc).__name__}: {exc}",
        }

    selected = external or managed
    if selected:
        return {
            "ready": True, "bindings": True, "browser": selected,
            "source": "system" if external else "playwright",
            "detail": ("ready using the installed browser" if external
                       else "ready using Playwright Chromium"),
            "fix": "", "error": "",
        }
    return {
        "ready": False, "bindings": True, "browser": None, "source": None,
        "detail": "Playwright is installed, but no Chrome-family browser was found",
        "fix": ("Run `python -m playwright install chromium`, or set "
                "VIDPIPE_CHROMIUM to chrome.exe, then restart Vidpipe."),
        "error": "browser executable missing",
    }


class Level3Sniffer:
    level = 3

    def __init__(self, ctx: LevelContext) -> None:
        self.ctx = ctx

    def available(self) -> bool:
        return bool(browser_capture_status(self.ctx.cfg.sniffer)["ready"])

    def run(self, url: str, out_dir: Path) -> LevelOutcome:
        started = time.monotonic()
        ctx = self.ctx
        cfg = ctx.cfg.sniffer
        if ctx.capture:
            return self._run_extension_capture(url, started)
        if not ctx.cfg.sniffer.enabled:
            raise SnifferUnavailableError(
                "level 3 disabled",
                user_message="Browser capture is turned off.",
                remediation="Run with --allow-sniffer, or enable it in Settings, to let Vidpipe watch a real browser session.",
            )
        status = browser_capture_status(cfg)
        if not status["ready"]:
            raise SnifferUnavailableError(
                status.get("error") or status.get("detail") or "browser capture unavailable",
                user_message="Level 3 is enabled, but the browser-capture component is not ready.",
                remediation=status.get("fix") or "Run install-browser-capture.bat and restart Vidpipe.",
            )
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:  # noqa: BLE001
            raise SnifferUnavailableError(
                f"playwright import failed: {exc}",
                user_message="The browser-capture component is not installed.",
                remediation="Install it with `pip install playwright` and `playwright install chromium`.",
            ) from exc

        ctx.events.publish("level_start", job=ctx.job_id, level=3, detail="browser capture")
        ctx.telemetry.event("sniffer_launched", url=url)
        observed: List[Dict[str, Any]] = []
        license_hits: List[str] = []
        played = False
        title = ""

        with sync_playwright() as playwright:
            launch_options: Dict[str, Any] = {"headless": cfg.headless}
            if status.get("browser"):
                launch_options["executable_path"] = status["browser"]
            try:
                browser = playwright.chromium.launch(**launch_options)
            except Exception as exc:  # noqa: BLE001
                raise SnifferUnavailableError(
                    f"browser launch failed: {type(exc).__name__}: {exc}",
                    user_message="Level 3 could not start Chromium.",
                    remediation=("Run `vidpipe.bat doctor`. If Chromium moved, set "
                                 "VIDPIPE_CHROMIUM to its executable and restart Vidpipe."),
                ) from exc
            try:
                context = browser.new_context(user_agent=cfg.user_agent or ctx.cfg.network.user_agent)
                context.add_init_script(INIT_SCRIPT)
                page = context.new_page()

                def on_request(request: Any) -> None:
                    if is_license_url(request.url):
                        license_hits.append(request.url)

                def on_response(response: Any) -> None:
                    try:
                        headers = response.headers
                        mime = (headers.get("content-type") or "").split(";")[0].strip().lower()
                        size = int(headers.get("content-length") or 0)
                    except Exception:  # noqa: BLE001
                        mime, size = "", 0
                    target = response.url
                    kind = looks_like_manifest(target)
                    mime_ok = any(mime.startswith(prefix) for prefix in MEDIA_MIME_ALLOW)
                    if kind is None and not mime_ok:
                        return
                    if kind == PROGRESSIVE and cfg.min_media_bytes > 0 and size and size < cfg.min_media_bytes:
                        return
                    observed.append({"url": target, "mime": mime, "size": size, "kind": kind})

                page.on("request", on_request)
                page.on("response", on_response)
                page.goto(url, wait_until="domcontentloaded", timeout=cfg.timeout_s * 1000)
                try:
                    page.wait_for_load_state("networkidle", timeout=5000)
                except Exception:  # noqa: BLE001
                    pass
                title = (page.title() or "").strip()
                played = self._nudge_playback(page) if cfg.play_attempt else False
                settle = float(ctx.cfg.pipeline.sniffer_settle_seconds)
                # A visible browser is specifically for pages that need a user
                # click. Six seconds made that mode practically unusable.
                if not cfg.headless:
                    settle = max(settle, 15.0)
                page.wait_for_timeout(int(settle * 1000))
                try:
                    eme = page.evaluate(f"window.{EME_FLAG} || []") or []
                except Exception:  # noqa: BLE001
                    eme = []
            finally:
                browser.close()

        if eme or license_hits:
            evidence = ", ".join(str(item) for item in (list(eme)[:3] + license_hits[:2]))
            ctx.telemetry.event("drm_abort", level=3, evidence=evidence[:200])
            Verdict(
                kind=DRM, system="EME", source=f"browser session for {url}",
                evidence=f"encrypted-media request: {evidence[:200]}",
            ).raise_if_blocked()

        candidates = self._rank(observed)
        if not candidates:
            raise NoMediaFoundError(
                f"browser capture saw no media requests for {url}",
                user_message="The browser loaded the page but never requested a media stream.",
                remediation="The media may require a login, or playback may not have started. Nothing was downloaded.",
            )

        helper = Level2Generic(ctx)
        last_error: Optional[Exception] = None
        for candidate in candidates[:6]:
            try:
                media = helper.resolve(candidate, referer=url)
            except VidpipeError as exc:
                if exc.code in HARD_STOP_CODES:
                    raise
                last_error = exc
                continue
            ctx.telemetry.event("sniffer_captured", url=url, signal=candidate.kind, played=played)
            return LevelOutcome(
                level=3,
                status="ok",
                media=media,
                title=safe_filename(title or "capture"),
                info={"signal": "browser_capture", "kind": candidate.kind,
                      "manifest": candidate.url, "observed": len(observed),
                      "playback_started": played},
                expects_audio=media.expects_audio,
                subs_available=bool(media.subtitles),
                notes=[f"observed {len(observed)} media request(s)",
                       f"playback nudge: {'ok' if played else 'not needed/failed'}"],
                seconds=round(time.monotonic() - started, 3),
            )
        raise NoMediaFoundError(
            f"captured {len(candidates)} media URL(s) but none could be read: {last_error}",
            user_message="Vidpipe saw the stream but could not read it outside the browser session.",
        )

    def _run_extension_capture(self, url: str, started: float) -> LevelOutcome:
        """Resolve clear media URLs observed by the paired Chrome extension."""
        ctx = self.ctx
        capture = dict(ctx.capture or {})
        page_url = str(capture.get("page_url") or url)
        drm_signals = [str(item) for item in (capture.get("drm_signals") or [])]
        observed: List[Dict[str, Any]] = []
        for item in (capture.get("candidates") or [])[:50]:
            if not isinstance(item, dict):
                continue
            target = str(item.get("url") or "")
            if is_license_url(target):
                drm_signals.append(f"license request: {target}")
                continue
            mime = str(item.get("mime") or "").split(";")[0].strip().lower()
            kind = item.get("kind") or looks_like_manifest(target)
            try:
                size = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            observed.append({"url": target, "mime": mime, "size": size, "kind": kind})

        if drm_signals:
            evidence = ", ".join(drm_signals[:3])
            ctx.telemetry.event("drm_abort", level=3, source="chrome_extension",
                                evidence=evidence[:200])
            Verdict(kind=DRM, system="EME", source=f"Chrome extension for {page_url}",
                    evidence=evidence[:300]).raise_if_blocked()

        candidates = self._rank(observed)
        if not candidates:
            raise NoMediaFoundError(
                "Chrome extension supplied no clear media requests",
                user_message="The extension did not capture a downloadable media request.",
                remediation="Press Start capture, play the video, then send it to Vidpipe.",
            )

        ctx.events.publish("level_start", job=ctx.job_id, level=3,
                           detail="Chrome extension capture")
        ctx.telemetry.event("sniffer_launched", url=page_url, source="chrome_extension")
        helper = Level2Generic(ctx)
        last_error: Optional[Exception] = None
        for candidate in candidates[:6]:
            try:
                media = helper.resolve(candidate, referer=page_url)
            except VidpipeError as exc:
                if exc.code in HARD_STOP_CODES:
                    raise
                last_error = exc
                continue
            ctx.telemetry.event("sniffer_captured", url=page_url,
                                signal=candidate.kind, source="chrome_extension", played=True)
            return LevelOutcome(
                level=3, status="ok", media=media,
                title=safe_filename(str(capture.get("title") or "capture")),
                info={"signal": "chrome_extension", "kind": candidate.kind,
                      "manifest": candidate.url, "observed": len(observed),
                      "playback_started": True},
                expects_audio=media.expects_audio,
                subs_available=bool(media.subtitles),
                notes=[f"Chrome extension observed {len(observed)} media request(s)"],
                seconds=round(time.monotonic() - started, 3),
            )
        raise NoMediaFoundError(
            f"extension captured {len(candidates)} media URL(s) but none could be read: {last_error}",
            user_message="The extension saw the stream, but Vidpipe could not read the clear URL.",
            remediation="Streams tied to login cookies are intentionally not copied from Chrome.",
        )

    def _nudge_playback(self, page: Any) -> bool:
        """Ask existing <video> elements to play. No click-hunting, no evasion."""
        script = """
        (() => {
          const videos = Array.from(document.querySelectorAll('video'));
          let started = 0;
          for (const video of videos) {
            try { video.muted = true; const p = video.play(); if (p && p.catch) p.catch(() => {}); started++; }
            catch (e) {}
          }
          return started;
        })();
        """
        try:
            return bool(page.evaluate(script))
        except Exception:  # noqa: BLE001
            return False

    def _rank(self, observed: List[Dict[str, Any]]) -> List[Candidate]:
        seen: set[str] = set()
        ranked: List[Candidate] = []
        order = {HLS: 0, DASH: 0, PROGRESSIVE: 1, None: 2}
        for item in sorted(
            observed,
            key=lambda entry: (order.get(entry["kind"], 2), -int(entry.get("size") or 0)),
        ):
            url = item["url"]
            if url in seen:
                continue
            seen.add(url)
            kind = item["kind"] or (
                HLS if "mpegurl" in item["mime"] else DASH if "dash+xml" in item["mime"] else PROGRESSIVE
            )
            ranked.append(Candidate(url=url, signal="browser_capture", kind=kind))
        return ranked
