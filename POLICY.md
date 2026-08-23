# What Vidpipe refuses to do

This file is linked from the error messages, so it is written for the person who
just hit a refusal, not for a lawyer.

## Hard refusals

| Situation | What happens | Why |
| --- | --- | --- |
| Widevine, PlayReady, FairPlay, ClearKey, Marlin or `cenc` signalled in a manifest, page or license request | Job stops immediately with `DRM_PROTECTED`. No segment is fetched. | Removing DRM is illegal in most jurisdictions and is not a feature gap we intend to close. |
| Paywall / login wall detected (HTTP 401/402/403 with subscription markers, or paywall text in the page) | Job stops with `AUTH_REQUIRED`. | Vidpipe has no credential store, no cookie import and no session sharing. A paid stream stays paid. |
| AES-128 encrypted HLS reached through Level 2 or 3 | Job stops before segment download; the current top-level code is `NO_MEDIA_FOUND`. | The manifest layer rejects encryption explicitly, but candidate aggregation currently maps the final message to “media links found but unreadable.” No encrypted bytes are written. |
| A site's terms of service forbid downloading | Vidpipe cannot detect this, so it is on you. | See below. |

There is no flag, config key or environment variable that turns any of these
off. If you find one, it is a bug.

## What Vidpipe does do

* Wraps upstream **yt-dlp** (Level 1) and keeps it updated.
* Parses openly published manifests and page signals (Level 2): `<video>`,
  `<source>`, `.m3u8`, `.mpd`, JSON-LD, OpenGraph, plain media URLs.
* Optionally observes media requests in a real browser you can watch
  (Level 3), and aborts the moment a DRM license request appears.
* Muxes video, audio, subtitles and chapters into one playable file.

## Rate limiting is part of the policy, not a setting we hide

Defaults are conservative on purpose: 2-4 segment workers and a few requests
per second, with a per-domain token bucket. `--i-accept-ban-risk` raises the
ceiling to 32 workers; the name is deliberate. Hammering a host is how you get
your own IP blocked and how small sites get hurt.

If a server answers 429 or 503, Vidpipe backs off and slows that domain down for
the rest of the session. It does not rotate IPs, spoof many identities, or retry
forever.

## Your responsibility

Copyright law and site terms of service are yours to respect. Vidpipe is a
transport tool: it does not know whether you own the content, have a licence,
are archiving your own uploads, or are doing something you should not. Sensible
uses are personal archiving, offline viewing of freely available material, and
downloading your own media.

## Data handling

Telemetry is a local JSONL file under the Vidpipe state directory
(`vidpipe doctor` prints the path). Nothing is uploaded anywhere: there is no
server to upload it to. Disable it with `vidpipe config --set telemetry_enabled=false`.

The local UI binds to `127.0.0.1` only, requires a per-session token, and
rejects requests with a foreign `Host` header, so a web page you visit cannot
drive your downloader.
