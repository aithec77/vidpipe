"""Open a finished download - or its folder - in the OS file manager.

The GUI runs on localhost and can spawn processes, so the route that calls
this stays token-authed and confines job paths to the configured output
folder. This module only builds the right argv per platform and keeps the
actual spawn behind an injectable seam for tests.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional, Union

from .errors import VidpipeError

Opener = Callable[[List[str]], None]


def _default_opener(argv: List[str]) -> None:
    # Fire and forget: the file manager outlives this process, and explorer.exe
    # exits 1 even on success, so there is no return code worth checking.
    subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def argv_for(path: Union[str, Path], *, select: bool, platform: Optional[str] = None) -> List[str]:
    """The file-manager command for `path` on `platform`.

    select=True reveals the file inside its folder (Linux has no portable
    "select", so the containing folder is opened instead); select=False opens
    the target itself, which for a video means the default player.
    """
    target = Path(path)
    system = platform or sys.platform
    if system.startswith("win"):
        return ["explorer", "/select,", str(target)] if select else ["explorer", str(target)]
    if system == "darwin":
        return ["open", "-R", str(target)] if select else ["open", str(target)]
    if select:
        target = target.parent
    return ["xdg-open", str(target)]


def reveal_path(path: Union[str, Path], *, select: bool = True, opener: Optional[Opener] = None) -> None:
    run = opener or _default_opener
    try:
        run(argv_for(path, select=select))
    except OSError as exc:
        raise VidpipeError(
            f"could not open the file manager for {path}: {exc}",
            user_message="The file manager could not be opened on this system.",
        ) from exc
