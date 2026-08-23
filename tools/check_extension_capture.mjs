#!/usr/bin/env node
/**
 * Guard rail for the browser capture classifier.
 *
 * background.js runs in a service worker, so the unit tests in tests/ cannot
 * reach it. These are the two rules that broke in the field:
 *
 *   1. A bare "license"/"drm"/"certificate" substring is not DRM evidence.
 *      One match used to flag the whole tab and grey out Send for clear video.
 *   2. One adaptive stream must be one row. Byte-range requests differ only in
 *      volatile parameters, so keying candidates on the raw URL turned a single
 *      film into hundreds of kilobyte-sized "candidates" that pushed every
 *      other media request out of the list.
 *
 * Run it:  node tools/check_extension_capture.mjs
 * Exit code 1 means the capture classifier regressed.
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
const source = readFileSync(join(here, "..", "browser-extension", "background.js"), "utf8");

const noop = () => {};
const listener = { addListener: noop };
const sandbox = {
  chrome: {
    storage: { session: { get: noop, set: noop }, local: { get: noop, set: noop } },
    webRequest: { onHeadersReceived: listener, onBeforeRequest: listener },
    runtime: { onMessage: listener, sendMessage: noop },
    action: { setBadgeText: noop, setBadgeBackgroundColor: noop },
    tabs: { get: noop },
    scripting: { executeScript: noop }
  },
  fetch: noop,
  URL,
  console
};

const context = vm.createContext(sandbox);
vm.runInContext(source, context, { filename: "background.js" });

const { isLicenceUrl, groupKeyFor, parseContentRange, classify, manifestHint,
        segmentBase, mergeDomPayload } = context;

let failures = 0;
function check(label, actual, expected) {
  const ok = JSON.stringify(actual) === JSON.stringify(expected);
  if (!ok) {
    failures += 1;
    console.error(`FAIL  ${label}\n      expected ${JSON.stringify(expected)}\n      actual   ${JSON.stringify(actual)}`);
  }
  return ok;
}

// --- rule 1: real licence traffic still blocks -----------------------------
for (const url of [
  "https://example.com/widevine/license?asset=7",
  "https://example.com/playready/rightsmanager.asmx",
  "https://example.com/drm-proxy/acquire",
  "https://example.com/license",
  "https://example.com/licence?asset=7",
  "https://example.com/getLicense",
  "https://example.com/wv/cert"
]) {
  check(`licence detected: ${url}`, isLicenceUrl(url), true);
}

// --- rule 1: ordinary media must not be mistaken for a licence -------------
for (const url of [
  "https://example.com/licensed-content/feature.mp4",
  "https://example.com/licenses/open-source.html",
  "https://example.com/license/master.m3u8",
  "https://example.com/license/player.js",
  "https://example.com/hls/segment-1.ts",
  "https://example.com/videoplayback?mime=video%2Fmp4&range=0-524287",
  ""
]) {
  check(`not a licence: ${url}`, isLicenceUrl(url), false);
}

// --- rule 2: byte ranges of one resource collapse into one group -----------
const base = "https://example.com/videoplayback?id=abc&itag=137&mime=video%2Fmp4";
const first = groupKeyFor(`${base}&range=0-524287&rn=1&rbuf=0`);
const second = groupKeyFor(`${base}&range=524288-1048575&rn=2&rbuf=4200`);
const third = groupKeyFor(`${base}&sq=42&rn=17`);
check("range requests share a group", first === second, true);
check("sequence requests share the same group", first === third, true);
check("stable parameters survive grouping", first.includes("itag=137"), true);
check("volatile parameters are dropped", /range=|rn=|rbuf=|sq=/.test(first), false);

// A genuinely different resource must NOT be merged into that group.
const other = groupKeyFor("https://example.com/videoplayback?id=abc&itag=140&mime=audio%2Fmp4&range=0-99");
check("a different track stays separate", first === other, false);

// Malformed input must not throw.
check("unparseable url falls back", groupKeyFor("not a url"), "not a url");

// --- rule 2: the honest total comes from Content-Range --------------------
check("content-range total is read",
      parseContentRange("bytes 0-524287/1618087936"),
      { first: 0, last: 524287, total: 1618087936 });
check("unsatisfied range is ignored", parseContentRange("bytes */1618087936"), null);
check("missing header is ignored", parseContentRange(""), null);

// --- classification sanity ------------------------------------------------
check("m3u8 is hls", classify("https://example.com/a/master.m3u8", ""), "hls");
check("mpd is dash", classify("https://example.com/a/manifest.mpd", ""), "dash");
check("segments are not candidates", classify("https://example.com/a/seg-1.m4s", "video/mp4"), null);
check("extensionless video mime is progressive",
      classify("https://example.com/videoplayback?id=abc", "video/mp4"), "progressive");

// --- step 1: manifests requested over fetch/XHR without an extension ------
check("query-parameter manifest is hls",
      manifestHint("https://example.com/api/stream?fmt=m3u8&id=7", ""), "hls");
check("query-parameter manifest is dash",
      manifestHint("https://example.com/api/stream?fmt=mpd&id=7", ""), "dash");
check("extensionless master is hls",
      manifestHint("https://example.com/hls/master", "text/plain"), "hls");
check("extensionless playlist is hls",
      manifestHint("https://example.com/v/playlist?token=x", "application/octet-stream"), "hls");
// ... and the shapes that must never be mistaken for a manifest.
check("the page itself is not a manifest",
      manifestHint("https://example.com/playlist?list=abc", "text/html"), null);
check("index.html is not a manifest",
      manifestHint("https://example.com/index.html", ""), null);
check("a script is not a manifest",
      manifestHint("https://example.com/player/master.js", "application/javascript"), null);
check("an image is not a manifest",
      manifestHint("https://example.com/master.png", "image/png"), null);
check("a segment is not a manifest",
      manifestHint("https://example.com/playlist/seg-12.ts", "video/mp2t"), null);
check("an ordinary asset is not a manifest",
      manifestHint("https://example.com/css/master.css", "text/css"), null);

// --- step 2: segments collapse onto one base address ----------------------
const segA = segmentBase("https://cdn.example.com/hls/720p/seg-1.ts?token=aaa");
const segB = segmentBase("https://cdn.example.com/hls/720p/seg-902.ts?token=bbb");
check("segments share one base address", segA === segB, true);
check("the base address keeps the path", segA, "https://cdn.example.com/hls/720p/seg-*.ts");
check("quality stays in the base address",
      segmentBase("https://cdn.example.com/dash/video_720p_00012.m4s"),
      "https://cdn.example.com/dash/video_720p_*.m4s");
check("a different quality stays separate",
      segmentBase("https://cdn.example.com/dash/video_360p_00012.m4s") === segmentBase("https://cdn.example.com/dash/video_720p_00012.m4s"),
      false);
check("numbered directories collapse too",
      segmentBase("https://cdn.example.com/live/17/chunk.m4s"),
      "https://cdn.example.com/live/*/chunk.m4s");
check("unparseable segment url falls back", segmentBase("not a url"), "not a url");

// --- step 3: what a frame reports about its own <video> -------------------
const domCapture = { candidates: [] };
const domOutcome = mergeDomPayload(domCapture, {
  sources: [{ url: "https://example.com/a/master.m3u8", mime: "", role: "video" }],
  mse: false, frameUrl: "https://example.com/embed", isTopFrame: false
});
check("an iframe source becomes a candidate", domCapture.candidates.length, 1);
check("the iframe origin is recorded", domCapture.candidates[0].source, "iframe");
check("the dom source keeps its kind", domCapture.candidates[0].kind, "hls");
check("no licence was collected", domOutcome.licences, []);

const mseCapture = { candidates: [] };
mergeDomPayload(mseCapture, { sources: [], mse: true, isTopFrame: true });
check("a blob: player is explained, not ignored", mseCapture.playerNotes.length, 1);
check("a blob: player adds no candidate", mseCapture.candidates.length, 0);

const licenceCapture = { candidates: [] };
const licenceOutcome = mergeDomPayload(licenceCapture, {
  sources: [{ url: "https://example.com/widevine/license?asset=7", mime: "", role: "video" }],
  isTopFrame: true
});
check("a licence url from the dom is refused", licenceCapture.candidates.length, 0);
check("the licence url is reported back", licenceOutcome.licences.length, 1);

if (failures) {
  console.error(`\nextension capture check: ${failures} failure(s)`);
  process.exit(1);
}
console.log("extension capture check: clean");
