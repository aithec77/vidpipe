# Architecture

This document explains the decisions the design note asked for, and the two or three places
where the note was wrong or under-specified.

## 1. One owner for "URL -> playable file with audio + subtitles"

The Conway inference in the note is the main structural risk: extractor / ffmpeg / UI /
browser people each ship a correct module and the user gets a silent file. The code answers
it with a hard rule:

**Levels find media. Only the pipeline delivers files.**

- `levels/level1_ytdlp.py`, `levels/level2_generic.py`, `levels/level3_sniffer.py` all return
  the same `LevelOutcome` and never write into the output folder.
- `pipeline.Pipeline._deliver` is the single funnel: probe -> assemble -> verify -> move.
- Every success metric (silent-file rate, subtitle embed rate, level success) is emitted by
  the pipeline, not by the levels, so no module can grade its own homework.

If someone adds a level 4 tomorrow, it inherits the audio guarantee for free. That is the
intended shape of the seam.

## 2. Level contract

```
LevelOutcome(level, status, path?, media?, title, subs[], chapters[],
             expects_audio, subs_available, already_muxed, notes[])
```

Two shapes of success:

- `path` set: the level produced a finished file (yt-dlp). The pipeline still probes it.
- `media` set: the level produced a `MediaSet` of tracks (generic parse, browser capture).
  The pipeline downloads segments through the shared pool and muxes.

`expects_audio` is the important field. It comes from the manifest, not from a guess:
`MediaSet.audio_declared` is true when a master playlist or MPD advertised an audio
rendition. "The manifest promised audio" is what makes a missing audio track a bug instead
of a legitimate video-only download.

## 3. Delivery: the silent-file gate

The note's #1 novice failure gets a deterministic path:

1. `media.probe()` runs `ffprobe -show_format -show_streams -show_chapters` on the result.
2. `media.decide_mux_plan()` chooses container, `copy` vs `reencode`, and subtitle mode
   (`copy` for MKV, `mov_text` for MP4, `sidecar` when the track cannot be embedded).
3. `media.verify_output()` re-probes the muxed file.
4. If audio was expected and is absent:
   - level 1: `Level1Ytdlp.repair_audio()` fetches a bestaudio stream and remuxes
     (`silent_file_repaired`),
   - otherwise, with `mux.strict_av` on (default), the job fails with
     `SILENT_FILE_BLOCKED` and the output folder stays clean.

A delivered-but-silent file is treated as a defect, not a partial success. `selftest`
asserts this end to end with a manifest that declares audio and then 404s the audio playlist.

Subtitle embedding is reported from the probe of the finished file, never from the plan.
The first implementation compared `plan.subtitle_mode == "embed"` - a value the planner
never produces - and cheerfully reported "no subtitles" on files that had them. Ground truth
beats intent strings.

## 4. Rate limiting

`ratelimit.RateLimiter` holds:

- a global bounded semaphore sized by `network.workers`,
- a per-domain semaphore (`per_domain_workers`) and per-domain token bucket,
- an optional global byte bucket (`max_bytes_per_second`),
- exponential backoff with `Retry-After` support, and a rate penalty on 429/403 that halves
  the domain rate and recovers slowly.

Defaults are conservative (4 workers / 3 per domain / 4 rps). `Config.clamp()` refuses to
exceed 8 workers without `--i-accept-ban-risk` and returns warnings that both the CLI and the
GUI display. The design note's "max-speed default" anti-pattern is enforced in code, not in a
style guide.

## 5. yt-dlp updates

`ytdlp.YtdlpManager` implements the note's ranked-first item:

- versioned binaries in `tools/bin/yt-dlp-<version>`, plus a pointer file `tools/active.json`,
- SHA2-256 verification against the release checksum file before anything is activated,
- switching versions = rewriting the pointer, so a running download keeps its file handle,
- `defer_while_busy` skips the check while jobs run (status `deferred`),
- `keep_versions` retains N-1 so `--rollback` works offline,
- `tools/bundled/` provides an offline fallback; with no network the status is `offline`,
  never a crash,
- `YtdlpState.age_days` is derived from the release date encoded in the version string,
  which is what the "sessions on yt-dlp <= 7 days old" metric actually needs.

Statuses are a closed vocabulary: `updated`, `rolled_back`, `up_to_date`, `skipped`,
`deferred`, `offline`, `disabled`, `failed`.

## 6. DRM and paywalls

`drm.py` classifies four things and stops the pipeline on the first hard signal
(`HARD_STOP_CODES`), so no later level retries a protected stream:

- HLS: `#EXT-X-SESSION-KEY` / `#EXT-X-KEY` with `SAMPLE-AES*`, known key systems, license URLs,
- DASH: `ContentProtection` with the Widevine/PlayReady/FairPlay/ClearKey/Marlin/Nagra UUIDs,
- pages: EME calls (`requestMediaKeySystemAccess`) and DRM-shaped config keys,
- HTTP responses: 401/402, or 403 plus a paywall marker.

Deliberate asymmetry: **page prose never blocks a job.** "Members only" in a footer is not
evidence; entitlement lives in the HTTP response. This keeps the false-positive DRM abort
rate near zero, which is the metric the note asked for.

AES-128 HLS is refused explicitly (`manifest._reject_encrypted`) instead of being downloaded
into unplayable garbage. Not-DRM but still not ours to decrypt.

## 7. Generic level 2

One parser for every site, eight ranked signals: `direct_url`, `video_tag`, `source_tag`,
`m3u8_in_html`, `mpd_in_html`, `json_ld`, `open_graph`, `json_media_key`. Every attempt logs
which signal won, which is exactly the instrumentation the "Complex" quadrant needs before
anyone tunes selectors. `tools/lint_no_extractors.py` fails CI on site names in identifiers,
literals or comments; standard metadata property names are opted out with `# noqa: sites`.

The lint's first version matched the `x` of `x.com` inside `index`, `exc` and `max` and
flagged 30 innocent lines. A guard rail that cries wolf gets disabled, so identifier matching
now requires a whole site name and hostname matching requires a real TLD.

## 8. Level 3 is opt-in

The primary Level 3 in 0.10 is a Manifest V3 Chrome extension. The user starts capture in the
already-open video tab, presses Play, then submits the observed clear-media candidates to a
loopback-only bridge. A per-run pairing code is independent from the GUI token. The payload is
strictly page URL, title, media URL, MIME and byte size—never cookies, browser storage or auth
headers. EME or a licence URL returns a policy refusal before queue insertion.

The bridge creates a normal Level 3 queue job with a capture descriptor. `LevelContext.capture`
routes it through `Level3Sniffer._run_extension_capture`, then the same Level-2 manifest resolver,
rate limiter, media assembly and silent-file gate as every other path. Playwright remains only a
legacy optional fallback for command-line automatic navigation.

For the legacy automatic fallback, the browser that displays the local UI is not the capture
browser. That optional path launches a separate Playwright-controlled process. Resolution
order is an explicit config path, `VIDPIPE_CHROMIUM`, PATH/common Windows Chrome-family
locations, then Playwright's managed Chromium. A headed mode gives the user 15 seconds for a
manual Play click. `doctor` checks both the Python controller and selected executable.

Playwright is imported lazily inside `Level3Sniffer.run`, the level is absent from the
default pipeline order, and `doctor` reports it as unavailable rather than failing. Cold RAM
for level-1 users is unaffected - the note's "always-on Chromium" anti-pattern. The sniffer
aborts on DRM license requests seen through CDP and only accepts media MIME types above a
size threshold.

## 9. Visible status

`events.EventBus` publishes `status`, `progress`, `level`, `update`, `config` and `job`
events. The CLI prints them; the server relays them over SSE (`/api/events`) to the single-page
UI, which shows the L1 -> L2 -> L3 cards, the "why this level" log, live worker count and
bytes/s, and per-row failure text with a remediation line. Same core library, same events,
two front ends - the "breaking CLI for GUI" anti-pattern is structurally impossible here.

## 10. Telemetry and gates

`telemetry.py` writes JSONL locally and aggregates into the note's Success Criteria:
`silent_file_rate`, `playable_av_rate`, `update_success_rate`, `block_signal_rate`,
`subtitle_embed_rate`, `ytdlp_fresh_session_rate`, `sniffer_capture_rate`, plus level success
per host and median time-to-playable-file. `telemetry.go_no_go()` renders the release gates
with `PASS` / `FAIL` / `NO DATA`; `tools/metrics_report.py` prints it.

`NO DATA` is a first-class verdict. The gates cannot be satisfied by a build - only by runs.

## 11. What the note asked for and did not get

- **libmpv**: dropped. It is a player, not a downloader dependency; nothing in the pipeline
  needs it, and shipping it would add ~40 MB for zero download capability.
- **Adaptive concurrency (roadmap 9)**: not implemented. Presets plus per-domain penalties
  cover the ban risk; RTT-driven autotuning without a real corpus would be guesswork.
- **Delta updates (bit-rot option C)**: not implemented. Full binary is ~30 MB once a week.
- **loudnorm profiles (roadmap 10)**: config flag exists (`mux.loudnorm`), no profile matrix.
- **"CLI and GUI produce bit-identical output"**: they share one code path, so output is
  identical by construction; the 90-day target as written is not measurable.
- **Corpus success rates, retention, CVE targets**: not engineering deliverables of this
  build. The measurement path is here; the numbers require real traffic.

## 12. Test strategy

- `tests/` - unit tests per module, plus `test_pipeline_order.py` for the level fallback,
  hard-stop and silent-file behaviour with fake levels.
- `vidpipe/selftest.py` - integration on generated fixtures over a loopback HTTP server:
  separate A/V HLS, subtitles, progressive MP4, HTML signal, DRM abort, AES-128 refusal,
  silent-file block. No network, no external site, runs in about a second.
- `tools/lint_no_extractors.py` - the first constraint of the note, mechanised.

Run all three before shipping:

```
python -m unittest discover -s tests -t tests
python -m vidpipe selftest
python tools/lint_no_extractors.py
```
