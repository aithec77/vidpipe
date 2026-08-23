#!/usr/bin/env python3
"""Guard rail for the first binding constraint: no custom extractors.

The design note forbids per-site code. That is easy to agree with and easy to
violate one `if "somesite.com" in url` at a time, so the rule is mechanical:

* no site hostnames in string literals outside the allowlist,
* no site names in identifiers or comments,
* no per-site branching helpers.

Run it in CI:  python tools/lint_no_extractors.py
Exit code 1 means a per-site parser is creeping in.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import Iterable, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "vidpipe"

# Hosts we are allowed to name: our own loopback UI, the update source, and
# documentation/test placeholders.
ALLOWED_HOSTS = {
    "127.0.0.1", "localhost", "0.0.0.0", "::1",
    "github.com", "api.github.com", "objects.githubusercontent.com",
    "example.com", "www.example.com", "example.org", "example.net",
    "python.org", "www.python.org", "ffmpeg.org", "www.ffmpeg.org",
    "schema.org", "www.w3.org", "www.apple.com",
}

# Names that would only appear in per-site logic.
SITE_WORDS = (
    "youtube", "youtu.be", "ytimg", "vimeo", "tiktok", "instagram", "facebook",
    "twitter", "x.com", "twitch", "dailymotion", "rutube", "vk.com", "vkvideo",
    "odnoklassniki", "bilibili", "netflix", "hulu", "disney", "hbo", "kinopoisk",
    "okko", "wink", "premier", "soundcloud", "bandcamp", "coursera", "udemy",
)

# Identifier matching uses whole site names only. Matching the first label of
# a domain (the "x" of "x.com") flagged every `index`, `exc` and `max` in the
# codebase - which is exactly how a useful lint rule gets switched off for good.
IDENTIFIER_WORDS = tuple(sorted({
    part
    for word in SITE_WORDS
    for part in (word.split(".")[0], word.replace(".", ""))
    if len(part) >= 5
}))

# A dotted token is only a hostname if it ends in a plausible TLD. Without this,
# `os.replace` and `page.html` read as suspicious domains.
KNOWN_TLDS = {
    "com", "net", "org", "io", "co", "tv", "me", "be", "fm", "to", "dev", "app",
    "info", "biz", "xyz", "ru", "ua", "by", "kz", "us", "uk", "de", "fr", "es",
    "it", "nl", "pl", "jp", "cn", "br", "in", "tr", "ca", "au", "eu", "cc",
}

# yt-dlp's own option strings may mention sites; we only pass flags, never parse.
ALLOWED_LINE_MARKERS = ("noqa: sites",)

HOST_RE = re.compile(r"(?<![\w.])((?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,})(?![\w])", re.I)
FILE_EXTS = {".m3u8", ".mpd", ".mp4", ".m4a", ".ts", ".vtt", ".srt", ".webm", ".mkv",
             ".json", ".txt", ".py", ".html", ".exe", ".part", ".seg", ".bin", ".db",
             ".jsonl", ".md", ".bat", ".toml", ".ass", ".m3u", ".mov", ".opus", ".aac",
             ".mp3", ".wav", ".log", ".tmp", ".ico", ".css", ".js"}

Finding = Tuple[Path, int, str]


def python_files() -> Iterable[Path]:
    for path in sorted(PACKAGE.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def looks_like_filename(value: str) -> bool:
    lowered = value.lower()
    return any(lowered.endswith(ext) for ext in FILE_EXTS)


def check_string(path: Path, line: int, value: str, source_line: str) -> List[Finding]:
    findings: List[Finding] = []
    if any(marker in source_line for marker in ALLOWED_LINE_MARKERS):
        return findings
    lowered = value.lower()
    for word in SITE_WORDS:
        if word in lowered:
            findings.append((path, line, f"site-specific literal {value!r} mentions {word!r}"))
            return findings
    for match in HOST_RE.finditer(value):
        host = match.group(1).lower()
        if host.rsplit(".", 1)[-1] not in KNOWN_TLDS:
            continue  # attribute access and filenames are not hostnames
        if host in ALLOWED_HOSTS or looks_like_filename(host):
            continue
        if host.endswith(".m3u8") or host.endswith(".mpd"):
            continue
        findings.append((path, line, f"hostname {host!r} in literal {value[:60]!r}"))
    return findings


def check_names(path: Path, tree: ast.AST) -> List[Finding]:
    findings: List[Finding] = []
    for node in ast.walk(tree):
        name = None
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Name):
            name = node.id
        if not name:
            continue
        lowered = name.lower()
        for word in IDENTIFIER_WORDS:
            if word in lowered:
                findings.append((path, getattr(node, "lineno", 0),
                                 f"identifier {name!r} looks site-specific"))
                break
    return findings


def check_comments(path: Path, lines: List[str]) -> List[Finding]:
    findings: List[Finding] = []
    for index, line in enumerate(lines, start=1):
        if "#" not in line:
            continue
        comment = line.split("#", 1)[1].lower()
        for word in SITE_WORDS:
            if word in comment and "not " not in comment and "never" not in comment:
                findings.append((path, index, f"comment mentions {word!r}; keep logic generic"))
                break
    return findings


def main() -> int:
    findings: List[Finding] = []
    for path in python_files():
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        try:
            tree = ast.parse(text)
        except SyntaxError as exc:  # a syntax error is a lint failure too
            findings.append((path, exc.lineno or 0, f"syntax error: {exc.msg}"))
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                line_no = getattr(node, "lineno", 0)
                source_line = lines[line_no - 1] if 0 < line_no <= len(lines) else ""
                findings.extend(check_string(path, line_no, node.value, source_line))
        findings.extend(check_names(path, tree))
        findings.extend(check_comments(path, lines))

    if not findings:
        print(f"no-extractors lint: clean ({len(list(python_files()))} files)")
        return 0

    print("no-extractors lint: FAILED")
    for path, line, message in findings:
        print(f"  {path.relative_to(ROOT)}:{line}: {message}")
    print("\nSite support belongs upstream in yt-dlp, or in the generic signal")
    print("parser that treats every page the same way.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
