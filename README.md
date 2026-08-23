# Vidpipe 0.13.0

![version](https://img.shields.io/badge/version-0.13.0-blue) ![python](https://img.shields.io/badge/python-3.10%2B-blue) ![platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue) ![license](https://img.shields.io/badge/license-MIT-green)

A Windows-first video downloader that wraps **yt-dlp** and **ffmpeg** with a three-level
extraction cascade, a hard audio-verification gate, conservative rate limiting and runtime
yt-dlp updates. One core drives both the CLI and a local web UI; a Chrome extension covers
the players that build their URLs in JavaScript.

> **По-русски:** полное руководство — в [README.ru.md](README.ru.md).

```bat
vidpipe.bat get "URL"           :: download one video
vidpipe-gui.bat                 :: open the local web UI
```

## How it works

| Level | What it is | When it runs |
|---|---|---|
| 1. yt-dlp | a managed, self-updating yt-dlp binary | always first |
| 2. generic parse | HTML / JSON-LD / OpenGraph / `<video>` / `.m3u8` / `.mpd` signals, own segment downloader | when level 1 finds nothing |
| 3. browser capture | a Chrome extension observes media requests in the tab you are watching | manually, from the extension popup |

After assembly the file is **always** probed with ffprobe. If audio was expected but is
missing, the file is not handed over: audio is fetched and remuxed, or the job fails with
a readable `SILENT_FILE_BLOCKED`. That is the main defence against "video without sound".

## What Vidpipe refuses to do

- **No DRM removal.** Widevine / PlayReady / FairPlay / ClearKey are detected in manifests,
  pages and license requests — the job stops with `DRM_PROTECTED`.
- **No paywall or login bypass.** No cookie store, no account sharing, ever.
- **No site-specific parsers.** Site support lives upstream in yt-dlp; the ban is enforced
  by `tools/lint_no_extractors.py`.
- **No AES-128 HLS decryption.** Encrypted playlists are rejected, not "downloaded somehow".

Details and the reasoning: [POLICY.md](POLICY.md). A refusal comes with evidence —
`vidpipe why <url>` runs only the detectors, downloads nothing, and prints every check with
the exact clue that tripped it.

## Features

- Three-level cascade with one delivery owner: levels find media, only the pipeline ships files.
- Durable queue (SQLite, WAL): jobs survive a crash; interrupted ones return to `pending`.
- Local web UI: presets, quality/container/level override, subtitles and chapters, worker
  slider with an honest ban-risk warning, **speed limit in MB/s**, live progress over SSE.
- Finished downloads open straight from the queue: **Play** in the default player, **Folder**
  to reveal in the file manager, **Open** on the output folder in the footer.
- Subtitles embedded when the container allows, kept as sidecar files otherwise — and a job
  note names any track that was dropped, with the reason. Nothing disappears silently.
- Muxing is time-boxed and scaled to the input size: a hung ffmpeg fails the job with a
  readable message instead of hanging forever.
- Managed yt-dlp: atomic updates, SHA-256 verification, offline rollback.
- Localhost-only server with a per-session token and Host-header check; the extension pairs
  with a separate short code and never sends cookies, passwords or Authorization headers.
- Fully offline test-suite: 258 unit tests plus three Node wiring harnesses and a lint gate.

## Install

Requirements:

- Windows 10/11 (the core is cross-platform Python; the launchers are `.bat`)
- Python 3.10+
- `ffmpeg` and `ffprobe` on `PATH` (or set `VIDPIPE_FFMPEG` / `VIDPIPE_FFPROBE`)
- yt-dlp is downloaded and updated by the program itself; for offline machines, drop the
  binary into `tools/bundled/`
- For level 3: Chrome/Chromium and the `browser-extension` folder from the archive

Check the environment:

```bat
vidpipe.bat doctor
```

Three ways to run:

| File | What it does |
|---|---|
| `vidpipe.bat` | CLI: `vidpipe.bat get "URL"`, `vidpipe.bat queue run`, ... |
| `vidpipe-gui.bat` | serves the UI on `127.0.0.1:8677` and opens the browser |
| `build-exe.bat` | builds `dist\vidpipe.exe` with PyInstaller (CLI + UI in one file) |

`install-browser-capture.bat` installs only the optional legacy Playwright fallback —
not needed when the Chrome extension is used.

## Usage guide

### Web UI

1. Run `vidpipe-gui.bat`. The browser opens on the local UI (a token is injected per
   session, so no other web page can drive the downloader).
2. Paste a video or page URL, pick a preset, press **Download**.
3. Watch the pipeline cards (which level is working and why), the progress bar and the log.
4. In the queue, finished jobs offer **Play** and **Folder**; any finished/failed job can be
   **Retried**; **Clear finished** tidies the list.

Advanced section:

| Field | Meaning |
|---|---|
| Max quality | cap the resolution, or audio-only |
| Container | MKV keeps any codec and subtitles; MP4 is the compatible choice |
| Level | force one level instead of automatic fallback |
| Segment workers | above 8 needs the ban-risk checkbox — the server clamps otherwise |
| Subtitle languages | e.g. `ru,en` |
| **Speed limit (MB/s)** | `0` = unlimited; saved with your preferences, shown in the footer throttle line |
| Subtitles / chapters | embedded when possible, sidecar otherwise |
| Playwright fallback | optional legacy level 3; the Chrome extension is the primary one |

### Chrome extension (level 3)

1. Chrome → Extensions → enable **Developer mode** → **Load unpacked** → pick the
   `browser-extension` folder.
2. Run `vidpipe-gui.bat` and copy the pairing code from the extension card.
3. Paste the code into the extension popup and press **Test local bridge**.
4. On the video page: **Start capture**, then press Play.
5. The popup lists captured HLS/DASH/progressive candidates. Press **Download** on one, or
   **Download best match** and let Vidpipe pick.

The extension sends only the page URL, tab title, media URLs, MIME and size to the local
server. Any EME or licence signal blocks the send. See
[browser-extension/README.md](browser-extension/README.md).

### CLI

```bat
vidpipe.bat get "URL"                                :: balanced preset
vidpipe.bat get "URL" --preset safe                  :: slow and polite
vidpipe.bat get "URL" --quality 1080p --sub-langs ru,en
vidpipe.bat get "URL" --only-level 2                 :: skip yt-dlp
vidpipe.bat get "URL" --allow-sniffer                :: permit the browser level

vidpipe.bat queue add "URL" --preset safe
vidpipe.bat queue list / run / retry 7 / cancel 7 / clear

vidpipe.bat update --status / --check / --now / --rollback
vidpipe.bat why "URL" [--json]                       :: explain a refusal, detector by detector
vidpipe.bat doctor                                   :: environment check
vidpipe.bat selftest                                 :: 8 checks on local fixtures, no network
vidpipe.bat metrics --go-no-go / --json              :: local telemetry aggregates
vidpipe.bat config --set output_dir=D:\Video
```

Exit codes: `0` success, `1` failure, `2` policy refusal (DRM / login), `3` environment
problem, `4` cancelled — handy in batch scripts.

### Presets

| Preset | Workers | Per domain | Req/s | Levels | For |
|---|---|---|---|---|---|
| `safe` | 2 | 1 | 1.0 | 1, 2 | strict hosts, zero ban risk |
| `balanced` | 4 | 3 | 4.0 | 1, 2 | the default |
| `fast` | 8 | 6 | 10.0 | 1, 2 | fast network, your risk |
| `max-compat` | 3 | 2 | 2.0 | 1, 2, 3 | "nothing worked" — adds the browser level |

Above 8 workers you must pass `--i-accept-ban-risk` explicitly; the name is deliberate.
Hammering a host is how your own IP gets blocked. See [POLICY.md](POLICY.md).

## Troubleshooting

| Symptom | What it means |
|---|---|
| `DRM_PROTECTED` | the stream is protected; Vidpipe will not download it |
| `AUTH_REQUIRED` | login/subscription required; there is no bypass |
| `NO_MEDIA_FOUND` | links found but unreadable (incl. AES-128 HLS) — or the player builds URLs in JS; use the extension |
| `SILENT_FILE_BLOCKED` | audio was expected but could not be assembled; the file was deliberately not delivered |
| `RATE_LIMITED` | the site answered 429/403; drop to the `safe` preset |
| `TOOL_MISSING` | ffmpeg/ffprobe not found; see `vidpipe doctor` |
| `SNIFFER_UNAVAILABLE` | only the legacy Playwright fallback is missing; the Chrome extension still works |

False positive on a clear video? Run `vidpipe why "URL"` and attach the output to the bug
report — the detector gets fixed, the check is never disabled.

## Repository layout

```
vidpipe/
  config.py      presets, limits, clamp() against self-inflicted rate bans
  errors.py      error codes + user-facing text + remediation
  drm.py         Widevine / PlayReady / FairPlay / AES-128 / paywall detectors
  manifest.py    HLS / DASH / progressive -> MediaSet (no per-site parsers)
  http.py        HTTP client and segment pool with retry/resume
  ratelimit.py   token bucket: global + per-domain, penalties after 429
  media.py       ffprobe/ffmpeg: mux plan, assembly, output verification
  reveal.py      open a finished file / its folder in the OS file manager
  ytdlp.py       download, checksum, atomic swap, rollback
  levels/        the three levels behind one LevelOutcome contract
  pipeline.py    the single owner of "URL -> playable file"
  queue.py       SQLite queue and runner
  server.py      local HTTP+SSE server for the UI
  ui/index.html  the whole interface, no build step
  selftest.py    8 checks on local fixtures
tools/           no-extractors lint, metrics report, three Node wiring harnesses
tests/           258 unit tests, no network required
browser-extension/  Manifest V3: capture the current tab -> guarded localhost bridge
```

Design decisions: [ARCHITECTURE.md](ARCHITECTURE.md). Release history:
[CHANGELOG.md](CHANGELOG.md).

## Development

```bat
python -m unittest discover -s tests        :: 258 tests, fully offline
python -m vidpipe selftest                  :: end-to-end on generated fixtures
python tools\lint_no_extractors.py          :: the no-per-site-parsers gate
node tools\check_extension_capture.mjs      :: capture classifier wiring
node tools\check_popup_messages.mjs         :: popup message-zone wiring
node tools\check_ui_page.mjs                :: GUI page wiring
```

## Contributing

Bug reports welcome — for a refusal, attach `vidpipe why "URL" --json`. Pull requests must
keep the suite green and the lint gate clean; site-specific extraction logic belongs upstream
in yt-dlp, not here.

## License

MIT — see [LICENSE](LICENSE). yt-dlp and ffmpeg remain under their own licences.
