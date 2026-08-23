"""Runtime yt-dlp management: check, atomic install, rollback, age reporting.

Why a version pointer instead of overwriting the binary
------------------------------------------------------
On Windows you cannot replace an executable that a running worker has open,
and "atomic replace is racy with running workers" was the correct engineering
objection. So installs never touch the file in use:

    tools/bin/yt-dlp-2026.08.19.exe   <- new version lands here
    tools/active.json                 <- pointer, swapped with os.replace()

Workers resolve the pointer when a job starts. An in-flight download keeps
using the old file until it finishes; rollback is a pointer swap back.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.request import Request, urlopen

from .config import UpdateConfig
from .errors import ToolMissingError, UpdateError
from .telemetry import Telemetry

API_HOST = "api." + "github.com"
RELEASE_HOST = "github.com"
POINTER_NAME = "active.json"
STATE_NAME = "update-state.json"


# yt-dlp tags are date strings such as "2026.08.19". The tag is remote input
# that lands in a filesystem path and in a URL path, so anything containing a
# separator or a traversal segment is refused (CWE-22).
SAFE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")


def asset_name() -> str:
    if os.name == "nt":
        return "yt-dlp.exe"
    if sys.platform == "darwin":
        return "yt-dlp_macos"
    return "yt-dlp"


def _safe_version(version: str) -> str:
    """Return `version` if it is a usable release tag, else raise UpdateError.

    `install()` builds `bin_dir / f"yt-dlp-{version}"` and the download URL
    from this value, so an upstream response of "../../../evil" would write
    outside the managed tools folder.
    """
    tag = str(version).strip()
    if not SAFE_VERSION_RE.match(tag):
        raise UpdateError(
            f"refusing an unsafe release tag {tag[:60]!r}",
            user_message="The update server returned an unusable version name; nothing was installed.",
        )
    return tag


class Fetcher:
    """Tiny HTTP surface so tests can inject a fake upstream."""

    def __init__(self, timeout: float = 30.0, user_agent: str = "vidpipe-updater") -> None:
        self.timeout = timeout
        self.user_agent = user_agent

    def get_bytes(self, url: str) -> bytes:
        request = Request(url, headers={"User-Agent": self.user_agent, "Accept": "*/*"})
        with urlopen(request, timeout=self.timeout) as response:
            return response.read()

    def get_json(self, url: str) -> Dict[str, Any]:
        return json.loads(self.get_bytes(url).decode("utf-8", errors="replace"))


@dataclass
class YtdlpState:
    path: Optional[Path]
    version: str = "unknown"
    source: str = "missing"          # managed | bundled | path | missing
    installed_at: Optional[float] = None
    previous: Optional[Dict[str, Any]] = None
    last_check: Optional[float] = None

    @property
    def age_days(self) -> Optional[float]:
        """Age of the *release*, derived from yt-dlp's date-based version."""
        match = re.match(r"^(\d{4})\.(\d{2})\.(\d{2})", self.version or "")
        if not match:
            return None
        import datetime as _dt

        try:
            released = _dt.datetime(
                int(match.group(1)), int(match.group(2)), int(match.group(3)),
                tzinfo=_dt.timezone.utc,
            )
        except ValueError:
            return None
        return max(0.0, (time.time() - released.timestamp()) / 86400.0)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": str(self.path) if self.path else None,
            "version": self.version,
            "source": self.source,
            "installed_at": self.installed_at,
            "age_days": round(self.age_days, 2) if self.age_days is not None else None,
            "previous_version": (self.previous or {}).get("version"),
            "last_check": self.last_check,
        }


class YtdlpManager:
    def __init__(
        self,
        cfg: UpdateConfig,
        root: Path,
        telemetry: Optional[Telemetry] = None,
        fetcher: Optional[Fetcher] = None,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ) -> None:
        self.cfg = cfg
        self.root = Path(root)
        self.bin_dir = self.root / "bin"
        self.telemetry = telemetry
        self.fetcher = fetcher or Fetcher()
        self.runner = runner
        self._version_cache: Dict[str, str] = {}

    # ---- pointer bookkeeping ------------------------------------------
    @property
    def pointer_path(self) -> Path:
        return self.root / POINTER_NAME

    @property
    def state_path(self) -> Path:
        return self.root / STATE_NAME

    def _read_json(self, path: Path) -> Dict[str, Any]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _write_json_atomic(self, path: Path, data: Dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(path.parent), delete=False, suffix=".tmp"
        )
        try:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            handle.close()
        os.replace(handle.name, path)  # atomic pointer swap

    # ---- resolution ---------------------------------------------------
    def resolve(self) -> Path:
        pointer = self._read_json(self.pointer_path)
        candidate = pointer.get("path")
        if candidate and Path(candidate).is_file():
            return Path(candidate)
        bundled = self.root / "bundled" / asset_name()
        if bundled.is_file():
            return bundled
        found = shutil.which("yt-dlp") or shutil.which("yt-dlp.exe")
        if found:
            return Path(found)
        raise ToolMissingError(
            "yt-dlp not found",
            user_message="yt-dlp is missing, so Level 1 cannot run.",
            remediation="Run `vidpipe update --now` (needs internet) or drop yt-dlp into the tools/bundled folder.",
        )

    def version_of(self, path: Path) -> str:
        key = str(path)
        if key in self._version_cache:
            return self._version_cache[key]
        try:
            proc = self.runner(
                [str(path), "--version"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30,
            )
            version = (proc.stdout or "").strip().splitlines()[0] if proc.stdout else "unknown"
        except (OSError, subprocess.SubprocessError, IndexError):
            version = "unknown"
        self._version_cache[key] = version
        return version

    def state(self) -> YtdlpState:
        pointer = self._read_json(self.pointer_path)
        update_state = self._read_json(self.state_path)
        try:
            path = self.resolve()
        except ToolMissingError:
            return YtdlpState(path=None, source="missing", last_check=update_state.get("last_check"))
        source = "path"
        if pointer.get("path") and Path(pointer["path"]) == path:
            source = "managed"
        elif path.parent.name == "bundled":
            source = "bundled"
        return YtdlpState(
            path=path,
            version=pointer.get("version") if source == "managed" else self.version_of(path),
            source=source,
            installed_at=pointer.get("installed_at"),
            previous=pointer.get("previous"),
            last_check=update_state.get("last_check"),
        )

    # ---- upstream -----------------------------------------------------
    def latest_version(self) -> str:
        url = f"https://{API_HOST}/repos/{self.cfg.repo}/releases/latest"
        data = self.fetcher.get_json(url)
        tag = str(data.get("tag_name") or "").strip()
        if not tag:
            raise UpdateError("upstream response had no tag_name")
        return _safe_version(tag)

    def _download_verified(self, version: str) -> bytes:
        base = f"https://{RELEASE_HOST}/{self.cfg.repo}/releases/download/{version}"
        name = asset_name()
        payload = self.fetcher.get_bytes(f"{base}/{name}")
        digest = hashlib.sha256(payload).hexdigest()
        try:
            sums = self.fetcher.get_bytes(f"{base}/SHA2-256SUMS").decode("utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001 - no checksum file means no install
            raise UpdateError(f"checksum file unavailable: {exc}") from exc
        expected = None
        for line in sums.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[-1].strip() == name:
                expected = parts[0].strip().lower()
                break
        if expected is None:
            raise UpdateError(f"no checksum entry for {name} in SHA2-256SUMS")
        if expected != digest:
            raise UpdateError(f"checksum mismatch: expected {expected}, got {digest}")
        return payload

    # ---- install / rollback -------------------------------------------
    def install(self, version: Optional[str] = None) -> Dict[str, Any]:
        version = _safe_version(version) if version else self.latest_version()
        payload = self._download_verified(version)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        target = self.bin_dir / f"yt-dlp-{version}{'.exe' if os.name == 'nt' else ''}"
        handle = tempfile.NamedTemporaryFile(dir=str(self.bin_dir), delete=False, suffix=".part")
        try:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        finally:
            handle.close()
        os.replace(handle.name, target)
        if os.name != "nt":
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        pointer = self._read_json(self.pointer_path)
        previous = (
            {k: pointer.get(k) for k in ("version", "path", "installed_at")}
            if pointer.get("path")
            else None
        )
        self._write_json_atomic(
            self.pointer_path,
            {
                "version": version,
                "path": str(target),
                "installed_at": time.time(),
                "previous": previous,
            },
        )
        self._touch_check()
        self.prune()
        result = {"status": "updated", "version": version, "path": str(target),
                  "previous": (previous or {}).get("version")}
        if self.telemetry:
            self.telemetry.event("update_result", **result)
        return result

    def rollback(self) -> Dict[str, Any]:
        pointer = self._read_json(self.pointer_path)
        previous = pointer.get("previous") or {}
        path = previous.get("path")
        if not path or not Path(path).is_file():
            raise UpdateError(
                "no previous version to roll back to",
                user_message="There is no earlier yt-dlp version stored.",
            )
        self._write_json_atomic(
            self.pointer_path,
            {
                "version": previous.get("version", "unknown"),
                "path": path,
                "installed_at": time.time(),
                "previous": None,
                "rolled_back_from": pointer.get("version"),
            },
        )
        result = {"status": "rolled_back", "version": previous.get("version"),
                  "from": pointer.get("version")}
        if self.telemetry:
            self.telemetry.event("update_result", **result)
        return result

    def prune(self) -> List[str]:
        """Keep the active version plus N-1 for rollback; delete older files."""
        if not self.bin_dir.is_dir():
            return []
        pointer = self._read_json(self.pointer_path)
        keep = {pointer.get("path"), (pointer.get("previous") or {}).get("path")}
        files = sorted(
            (item for item in self.bin_dir.glob("yt-dlp-*") if item.is_file()),
            key=lambda item: item.stat().st_mtime,
            reverse=True,
        )
        removed: List[str] = []
        for index, item in enumerate(files):
            if str(item) in keep or index < self.cfg.keep_versions:
                continue
            try:
                item.unlink()
                removed.append(item.name)
            except OSError:
                pass
        return removed

    # ---- orchestration ------------------------------------------------
    def _touch_check(self) -> None:
        self._write_json_atomic(self.state_path, {"last_check": time.time()})

    def due_for_check(self) -> bool:
        last = self._read_json(self.state_path).get("last_check")
        if not last:
            return True
        return (time.time() - float(last)) >= self.cfg.interval_hours * 3600

    def maybe_update(
        self, busy: Optional[Callable[[], int]] = None, force: bool = False
    ) -> Dict[str, Any]:
        """Non-blocking-by-policy update. Never interrupts an active job."""
        if self.cfg.channel == "off" and not force:
            return {"status": "disabled"}
        if not force and not self.due_for_check():
            return {"status": "skipped", "reason": "checked recently"}
        if self.cfg.defer_while_busy and busy and busy() > 0 and not force:
            return {"status": "deferred", "reason": "downloads in flight"}
        if self.cfg.channel == "delegate":
            return self._delegate_update()
        try:
            latest = self.latest_version()
        except Exception as exc:  # noqa: BLE001 - offline is normal, not an error
            self._touch_check()
            result = {"status": "offline", "detail": str(exc)[:200]}
            if self.telemetry:
                self.telemetry.event("update_result", **result)
            return result
        current = self.state()
        if current.version == latest and current.source == "managed":
            self._touch_check()
            return {"status": "up_to_date", "version": latest}
        try:
            return self.install(latest)
        except Exception as exc:  # noqa: BLE001 - keep the old version working
            self._touch_check()
            result = {"status": "failed", "detail": str(exc)[:300],
                      "active_version": current.version}
            if self.telemetry:
                self.telemetry.event("update_result", **result)
            return result

    def _delegate_update(self) -> Dict[str, Any]:
        try:
            path = self.resolve()
        except ToolMissingError as exc:
            return {"status": "failed", "detail": exc.detail}
        try:
            proc = self.runner(
                [str(path), "-U"], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=300,
            )
            self._touch_check()
            self._version_cache.pop(str(path), None)
            status = "updated" if proc.returncode == 0 else "failed"
            result = {
                "status": status,
                "version": self.version_of(path),
                "detail": (proc.stdout or proc.stderr or "").strip()[:300],
            }
        except (OSError, subprocess.SubprocessError) as exc:
            result = {"status": "failed", "detail": str(exc)[:200]}
        if self.telemetry:
            self.telemetry.event("update_result", **result)
        return result
