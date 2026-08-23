# Changelog

## 0.13.0 - the result is one click away, and the cap is yours

### Added
- A finished download can be opened straight from the queue: "Play" opens the
  file in the default player, "Folder" reveals it in the file manager, and the
  footer's output folder has its own "Open" button. The endpoint resolves the
  stored path and refuses anything outside the configured output folder; a
  file that was moved or deleted says so instead of opening nothing.
- Speed limit in Advanced: cap the download throughput in MB/s (0 means
  unlimited). It is saved with the other preferences, shown in the footer
  throttle line, and applied to every new job.
- Job notes: a download that kept the video but lost a subtitle track now says
  so in its Result cell, with the language and the reason.
- `tools/check_ui_page.mjs` pins the GUI wiring that had no automated
  coverage, so a removed id or a dropped key fails CI instead of the browser.

### Fixed
- A failed subtitle track no longer disappears in silence: a warning and a
  status line say which language was dropped and why. The video is still
  always kept - that rule is unchanged.
- An empty or vanished subtitle file now counts as a reported drop; it used
  to skip past even the telemetry.
- Sidecar subtitle language detection no longer accepts any short suffix:
  `movie.1080p.vtt` used to be labelled language "1080p", which players
  ignored or rejected. Only BCP 47-shaped codes are accepted now.
- Muxing is time-boxed. A hung ffmpeg used to hold a job forever; the budget
  scales with the input size (10 minutes to 4 hours), and on timeout the job
  fails with a readable message.

## 0.12.7 - an error you can actually read

### Fixed
- The popup's message panel was invisible in a dark OS theme. `.message` set a
  light background and no text colour, so it inherited the near-white body
  colour and could only be read by selecting the text. Every panel that sets a
  background now sets its own colour, and the dark scheme restates both.
- An HLS capture showed "There is no direct URL to copy" instead of the real
  reason a send did not go through. `render()` runs from an 800 ms timer and
  wrote its advisory notes into the same element that held the result of
  pressing Download, so any error - a missing pairing code, a refusal from the
  app, a failed job - was replaced within one second by an unrelated note about
  the player. Advice now has its own zone, and the timer cannot touch the
  result of an action.
- Pressing Download twice started two status watchers that overwrote each
  other's lines. Only the newest watcher writes now.
- Reopening the popup lost the outcome of the last send. It is restored once on
  open, and a job that is still running is followed again.
- A bridge that is not running produced the browser's bare "Failed to fetch".
  The message now names the address and the next step, and an HTTP 401 says
  plainly that the pairing code has to be copied across.

### Added
- `tools/check_popup_messages.mjs` runs popup.js against a stubbed DOM and
  fails if the refresh timer can overwrite an action result, or if a coloured
  panel stops declaring its own text colour.

### Unchanged on purpose
- The advisory notes themselves. A MediaSource player really has no direct URL,
  and a byte-range stream really is not one file. That guidance was correct; it
  was simply displayed in place of the error instead of beside it.

## 0.12.6 - the console code page stops deciding

### Fixed
- A download that had already finished could still fail with
  `UnicodeDecodeError: 'charmap' codec can't decode byte 0x98`. Eight child
  processes were read in text mode without naming an encoding, so Python
  decoded them with the locale code page - cp1251 on a Russian Windows, where
  0x98 is undefined. ffprobe reports the file's own embedded metadata, so the
  video title travelled through exactly that pipe, at the end of the job,
  which is why the download looked complete before it broke. All eight now
  read UTF-8 and replace an impossible byte instead of raising.
- yt-dlp is a Python program, and it was told to write UTF-8 only on the
  download pipe - not on the metadata probe or the audio-repair pass. All
  three get the same environment now. Fixing one half of a pipe moves the
  crash instead of removing it.
- Printing a title can no longer end a run either: the CLI puts its output
  streams into replacement mode, so a legacy console shows `?` instead of a
  traceback after a successful download.

### Changed
- `vidpipe.bat` switches the console to UTF-8 (`chcp 65001`) and exports
  `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8:replace` to every runtime it
  launches: the bundled .exe, the local virtual environment and system
  Python. Cyrillic titles render instead of turning into mojibake.

### Added
- A contract test that parses the whole package and fails the suite if any
  text-mode subprocess call omits its encoding. This class of bug cannot come
  back one call site at a time.

## 0.12.5 - the setting you picked is the setting that is saved

### Fixed
- Choosing mp4 no longer snaps back to mkv, and the worker slider no longer
  jumps back to the preset value. The UI read its state from the stored
  config but only ever sent the container and the worker count inside a
  per-job payload, so `/api/config` never saw them and the next refresh
  redrew the old values. Every control in the Output and Network boxes now
  saves when you change it.
- A flat setting posted to `/api/config` - `{"container": "mp4"}`, the exact
  shape the UI is handed by `summary()` - used to be dropped in silence,
  because `Config` has no attribute of that name. Flat and nested shapes are
  both accepted now, nested wins on a conflict, and an unrecognised key comes
  back as a warning instead of vanishing with a 200.
- `Config.from_dict` swallowed the corrections `clamp()` reports, so asking
  for 12 workers quietly became 8 with no explanation anywhere. The server
  keeps those warnings now, and the UI says up front that going above 8 needs
  the acknowledgement.
- Stream segments no longer pollute the candidate list. A player fetching
  `seg-1.ts ... seg-900.ts` with a `video/*` content type produced up to a
  hundred kilobyte-sized rows, none of which is the film.

### Added
- More than 8 segment workers is reachable from the UI: one "accept the ban
  risk" checkbox next to the slider. Unchecked behaves exactly as before.
- Manifests requested over fetch/XHR without a file extension are recognised
  (Step 1 of the capture playbook): responses whose name or query string says
  m3u8, mpd, master, playlist, manifest or chunklist. Segments, pages,
  scripts, styles and images are excluded by construction.
- Segment streams are reported once, by base address with the counter cut off
  (Step 2), together with the number of segments seen and the bytes observed,
  plus a plain instruction to reload and press Play when the manifest itself
  was missed. These findings are diagnostic and never queued: a single
  segment is two seconds of video.
- The extension reads the page's own `<video>`/`<audio>` source in every
  frame (Step 3), so a third-party player inside an iframe is covered without
  switching the console execution context by hand. A `blob:`/MediaSource
  player is now reported as such instead of looking like "nothing found".

### Unchanged on purpose
- No site-specific extractors, no MediaSource reassembly, and no browser
  credentials or headers cross the extension bridge. The page Referer was
  already sent with every Level 2 and Level 3 manifest and segment request,
  which is what token-protected links need.

## 0.12.4 - answer every request, survive every failure

### Fixed
- A worker thread that hit an unexpected exception no longer takes the whole
  queue down with it.
- Cancelling a job in the instant it starts is no longer lost to a race
  between the claim and the cancel.
- Malformed numbers in an API request answer 400 instead of dropping the
  socket without a status line.
- The event stream no longer reuses id 0 for heartbeats, so a reconnect
  cannot replay the whole history.
- Concurrent progress updates no longer race on the byte counter.
- The bytes-per-second cap has a 16 KiB/s floor, so a stray `1` can no longer
  freeze a download instead of slowing it.
- IPv6 loopback hosts are accepted by the local-host guard.

### Security
- The yt-dlp release tag is validated against a strict pattern before it can
  reach a filesystem path (path traversal, CWE-22).

## 0.12.3 - the video outranks the subtitles

### Fixed
- A subtitle that cannot be fetched no longer costs you the video. yt-dlp
  writes subtitles *before* it downloads the media, so one rate-limited caption
  track used to abort the entire job. Level 1 now retries once without the
  subtitle flags, reuses the fragments it already has (`--continue`), and
  reports the skip in the job notes.
- A finished file is no longer thrown away when yt-dlp exits non-zero
  afterwards. `--print-to-file after_move:filepath` only fires once the media is
  downloaded, merged and moved, so a later failure (embedding subtitles,
  metadata, thumbnails) is now a note on a delivered file instead of
  "no media found".
- Cancel works during a silent download. Level 1 read yt-dlp's stdout directly,
  which blocks inside a read syscall, so the cancel flag was only checked when a
  line of output arrived: a stalled download could not be stopped and sat in
  "downloading" forever. Both pipes are now drained by threads and the flag is
  checked at least twice a second.
- yt-dlp is escalated from terminate to kill. A process that ignores SIGTERM
  used to wedge the worker thread on an unbounded wait().
- Both pipes are closed explicitly, so a job that starts two processes cannot
  leak file descriptors in the long-lived local server.

### Changed
- After 90 seconds without output Level 1 says so instead of looking frozen. It
  never kills the process on silence: ffmpeg is legitimately quiet while it
  merges a large file.

### Added
- `tests/test_level1_subtitles.py`: fixtures proving the video survives a
  subtitle failure, a complete file survives a later error, and a silent yt-dlp
  can still be cancelled.

## 0.12.2 - one stream is one row, and stderr no longer wedges Level 1

### Fixed

- **Level 1 could hang near the end of a long download.** `stdout` and `stderr`
  were both piped, but only `stdout` was read; `stderr` was collected after
  `process.wait()` returned. Once yt-dlp wrote more than the OS pipe buffer
  holds (~64 KB) it blocked on the write while Vidpipe blocked on the read, and
  neither side moved again. Fragment retries and extractor warnings are what
  fill that buffer, so the hang appeared late in large downloads and was
  indistinguishable from an interrupted transfer. `stderr` is now drained on a
  dedicated thread. Regression fixture: `tests/test_level1_stderr.py`.
- **Browser capture turned one adaptive stream into hundreds of candidates.**
  Candidates were keyed on the exact response URL, but adaptive players fetch
  byte ranges that differ only in volatile parameters (`range`, `sq`, `rn`,
  `rbuf`, ...). Every range became its own row, `slice(-100)` then discarded
  everything else, and each row advertised the size of a single chunk - so a
  feature-length video appeared as a wall of kilobyte-sized entries while the
  only self-contained files left in the list were adverts. Ranges of the same
  resource are now grouped, the real size is read from `Content-Range`, and the
  row reports how many ranges were seen.
- **The extension's licence heuristic flagged clear video.** `LICENSE_HINT`
  matched `drm`, `license`, `licence` or `certificate` anywhere in a URL, and a
  single match marked the whole tab as protected, which greyed out Send for
  every candidate. It now mirrors `is_license_url` in `vidpipe/drm.py`: strong
  patterns block outright, a bare `/license` path blocks only when it is not an
  ordinary media asset. This is the extension-side half of the false-positive
  fix that shipped for Python in 0.12.1.
- **Level 1 failures no longer hide yt-dlp's reason.** Every failure was
  reported as "yt-dlp could not download this URL", discarding the only
  actionable detail - a login demand, an expired media URL, or a format that no
  longer exists. yt-dlp's own refusal line is now included in the message.

### Changed

- The extension popup states plainly when a page streams in byte ranges, and
  points at Level 1 instead of offering a single range that is not the whole
  video. Reassembling those ranges would require per-site code, which
  `tools/lint_no_extractors.py` exists to prevent.
- `tools/check_extension_capture.mjs` exercises the capture classifier under
  Node, so the two rules above are covered by a check rather than by reading.

### Internal

- `expects_audio` in Level 1 was computed as `not audio_only() or True`, which
  is always `True`. With the default `level1_probe_first` the metadata probe
  overwrites it immediately, so no behaviour changed; the dead expression is
  gone and the strict default is now deliberate and commented.

## 0.12.1 - block only what is actually blocked

Two confirmed false positives made the DRM/paywall gate refuse legitimate links. Both are
fixed at the detector; the gate itself is unchanged and still not configurable.

- `classify_response` no longer treats paywall *prose* as a block. Any page whose HTML
  contained a marker string anywhere - footer, cookie banner, navigation link, or an article
  *about* paywalls - returned `PAYWALL` even on HTTP 200. Since `AUTH_REQUIRED` is a hard-stop
  code, that aborted the whole job with no fallback, contradicting README, ARCHITECTURE
  section 6 and POLICY.md, all of which state that only 401/402/403 carries entitlement.
  Markers on a readable response are now recorded as evidence on a `CLEAR` verdict.
- `is_license_url` no longer substring-matches `/licen[cs]e`. URLs such as
  `/licensed-content/video.mp4` and `/licenses/open-source.html` were read as licence
  traffic, and in the extension bridge a single such candidate returned
  `403 DRM_PROTECTED` for the entire capture. Licence patterns are now split into strong
  evidence (named DRM systems, real licence/DRM endpoints) and a weak `/license` path
  segment that does not apply to plain media, manifest or static asset URLs.
- New `vidpipe why <url>`: runs only the detectors, downloads nothing, and prints every
  check with the literal evidence behind its verdict. This is the supported way to tell a
  genuinely protected stream from a detector bug, and what to attach to a bug report.
- AES-128 HLS now raises its own `ENCRYPTED_STREAM` code instead of `MANIFEST_UNSUPPORTED`.
  It is deliberately not a DRM code and deliberately not a hard stop, so the pipeline stays
  free to fall through to Level 1, which decrypts AES-128 natively.
- The extension popup shows *which* signals triggered a DRM refusal instead of an
  unexplained "DRM detected", and job status no longer stops updating after ~60 seconds.
- The Chrome extension pairing card moved out of the collapsed "Advanced" section in the
  local UI, and `SNIFFER_UNAVAILABLE` now recommends the extension instead of only
  Playwright.
- Docs: corrected the README version header, the default output directory
  (`Downloads\Vidpipe`, matching `config.default_output_dir()`) and the extension README
  version. Removed the hand-maintained test count that had drifted.

Unchanged on purpose: real DRM still hard-stops. `ContentProtection` in DASH, DRM
`KEYFORMAT`/system UUIDs in HLS, EME key-system markers in page HTML, and yt-dlp's own DRM
reports all still refuse the job, and no code here decrypts anything.

## 0.12.0 - size-unlimited streaming and safe resume

- Removed the extension's 128 KB minimum and the localhost bridge's 10 GB metadata cap.
- Progressive media continues to stream to `.part`; response bodies are not accumulated in RAM.
- Resume now validates HTTP 206 and Content-Range before appending. If a server ignores Range,
  Vidpipe safely restarts that file instead of corrupting it.
- Byte-range segment resumes continue at the exact absolute offset.
- Disk-full, quota and filesystem single-file limits now return `STORAGE_FULL` and stop fallback
  attempts instead of surfacing as a generic error or redownloading through another level.

## 0.11.0 - candidate picker in the extension

- The popup now lists discovered page/network media with type, role, size and source.
- Every candidate has a one-click Download action; Download best match keeps automatic manifest
  ranking. Both queue the existing Vidpipe pipeline instead of bypassing mux via chrome.downloads.
- Start capture also scans generic `<video>`, `<audio>` and `<source>` elements before playback.
- Obvious HLS/DASH segment URLs are filtered from the picker to avoid hundreds of fake “videos”.
- The popup follows queued job status and shows the resulting filename or actionable failure.

## 0.10.0 - Chrome extension becomes Level 3

- Added an unpacked Manifest V3 extension that observes clear media responses in the active
  Chrome/Chromium tab and sends candidates to Vidpipe's localhost bridge.
- Added a per-run pairing code, extension-only API and origin-scoped CORS. The extension never
  receives the GUI token.
- Captures carry page URL, media URL, MIME and size only—never cookies, passwords, storage or
  authorization headers.
- EME and licence-request signals hard-stop before a queue row is created.
- Extension captures enter the existing Level 3 resolver, ffmpeg assembly and silent-file gate;
  Python Playwright is no longer required for the primary path.
- Playwright remains an optional legacy automatic fallback and is excluded from default EXE
  builds. The extension folder is copied next to the EXE.

## 0.9.1 - browser-capture activation fix

- Fixed the GUI state-key mismatch that reset the Level 3 checkbox every 2.5 seconds.
- Enabling browser capture now appends level 3 to an inherited `[1, 2]` preset automatically.
- Added a headed-mode checkbox for manual Play interaction and a readiness message in the UI.
- Level 3 now detects an installed Chrome, Chromium or Edge executable; `VIDPIPE_CHROMIUM`
  handles non-standard locations.
- Added `install-browser-capture.bat`; PyInstaller builds now collect the optional Playwright
  controller instead of producing an EXE in which Level 3 could never start.
- `doctor` now distinguishes missing Python bindings, missing browser and a broken Playwright
  driver, and reports the selected executable.

## 0.9.0 - first build

Built from the design note in COD-priority order. Rank 1-8 are implemented, 9-10 are not.

### Rank 1 - runtime yt-dlp update with rollback
- Versioned binaries plus an `active.json` pointer, so switching versions never touches a
  file a running download holds open.
- SHA2-256 verification against the release checksum file before activation.
- `--rollback` works offline because the previous version stays on disk.
- Update check is deferred while the queue is busy; missing network reports `offline`.
- Release age is derived from the version string, which is what the freshness metric needs.

### Rank 2 - automatic probe and A/V mux
- Every delivered file is probed with `ffprobe`.
- Separate tracks are muxed with stream copy; a failed copy retries once with an audio
  re-encode before failing.
- If audio was declared but is missing: yt-dlp path re-fetches audio and remuxes; other paths
  fail with `SILENT_FILE_BLOCKED` and deliver nothing.
- `expects_audio` comes from the manifest (`audio_declared`), not from a guess.

### Rank 3 - throttle and worker pool
- Global and per-domain token buckets, per-domain worker caps, optional byte-rate cap.
- Per-segment retry with resume of partial `.part` files.
- 429/403 apply a rate penalty and honour `Retry-After`.
- `Config.clamp()` refuses more than 8 workers without an explicit risk acknowledgement.

### Rank 4 - subtitles and chapters
- On by default with a language priority list; embedded as `copy` (MKV) or `mov_text` (MP4).
- Chapters written through an ffmetadata file.
- Tracks that cannot be embedded are kept as sidecar files and reported, not dropped silently.

### Rank 5 - visible pipeline
- Attempt log per level with status, reason and error code, including an explicit
  "browser capture is off" record so the fallback order is never a mystery.
- Event bus feeds the CLI and the browser UI over SSE: status text, progress, worker count,
  bytes/s, which level and which signal won.
- Single-page UI with four presets, L1/L2/L3 cards, queue table with per-row remediation text.

### Rank 6 - lazy sniffer and DRM messaging
- Playwright imported only when level 3 runs; off by default, enabled with `--allow-sniffer`.
- CDP media MIME allow-list plus a size threshold; aborts on DRM license requests.
- DRM and paywall detections produce explicit hard-stop messages. AES-128 is refused before
  segment fetching and currently reaches the top level as the generic `NO_MEDIA_FOUND` error;
  no encrypted bytes are written and the pipeline never falls through to browser capture.

### Rank 7 - level 2 signal instrumentation
- Eight ranked generic signals, each attempt records which one resolved the URL.
- Telemetry aggregates level success per host and signal hit-rate.

### Rank 8 - dual launch surface
- `vidpipe.bat` (CLI), `vidpipe-gui.bat` (local UI), `build-exe.bat` (PyInstaller), all on the
  same core library and the same job pipeline.
- CLI exit codes distinguish failure, policy refusal, environment problem and cancellation.

### Guard rails
- `tools/lint_no_extractors.py` fails CI on per-site parsers, site names in identifiers,
  literals or comments.
- `python -m vidpipe selftest`: 8 integration checks on generated fixtures over loopback,
  no network required.
- 148 unit tests across config, DRM, manifests, mux, queue, rate limiting, updates and the
  level pipeline.

### Not implemented
- libmpv (a player, not a downloader dependency).
- Adaptive concurrency by measured RTT (rank 9).
- Delta updates and advanced mux/loudnorm profiles (rank 10).
- Cookie or login handling of any kind, by policy.

### Known limitations
- Multi-segment WebVTT is not re-timed and concatenated; such subtitles fall back to sidecar.
- Paywall prose on a page does not block a job; only HTTP 401/402/403 responses do.
- The unsigned `.exe` triggers Windows SmartScreen.
- Corpus success rates and 30/60/90 targets from the design note are unmeasured: the
  measurement path ships, the numbers require real traffic.
