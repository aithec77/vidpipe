"use strict";

const MEDIA_MIME = [
  "application/vnd.apple.mpegurl", "application/x-mpegurl",
  "application/dash+xml", "application/mp4", "video/", "audio/"
];
const MEDIA_EXT = /\.(m3u8|mpd|mp4|m4v|webm|mov|m4a|mp3|aac|opus|flac)(?:[?#]|$)/i;
const SEGMENT_EXT = /\.(m4s|cmfv|cmfa|m4f|ts)(?:[?#]|$)/i;
// Step 1: players fetch the manifest with fetch()/XHR, and it frequently has
// no file extension at all - the format sits in a query parameter, or the file
// is simply called master/playlist. Those requests never appear under the
// DevTools "Media" filter, which is exactly why they were missed here too.
const MANIFEST_QUERY = /[?&][^&]*(?:m3u8|mpd)(?:[&=/.]|$)/i;
const MANIFEST_NAME = /\/(?:master|playlist|manifest|chunklist|index)(?:[-_.][a-z0-9]+)*(?:[?#]|$)/i;
const NOT_MANIFEST = /\.(?:html?|css|js|json|png|jpe?g|gif|webp|svg|ico|woff2?|ttf|mp4|webm|mkv|mov|mp3|aac|m4a|vtt|srt)(?:[?#]|$)/i;
// Mirrors is_license_url in vidpipe/drm.py. A strong hint names a real DRM
// system or a real licence endpoint. A bare "license"/"drm"/"certificate"
// substring is not evidence: the old single regex matched ordinary media paths
// and flagged the whole tab, which greyed out Send for perfectly clear video.
const LICENSE_STRONG = /(?:widevine|playready|fairplay|keyos|axinom|ezdrm|licen[cs]e[-_.]?(?:server|proxy|acquisition)|getlicen[cs]e|acquirelicen[cs]e|drm[-_/]?(?:proxy|token|gateway)|\/wv[/_]|\/fps[/_]|\/ckc(?:[/?#]|$))/i;
const LICENSE_WEAK = /\/licen[cs]e(?![a-z0-9-])/i;
const MEDIA_ASSET = /\.(?:m3u8|mpd|mp4|m4s|m4a|m4v|ts|webm|mkv|mov|aac|mp3|ogg|opus|flac|wav|vtt|srt|ass|jpg|jpeg|png|gif|webp|svg|css|js|woff2?)(?:[?#]|$)/i;

// Parameters that only identify a byte range or a segment index. These are
// generic streaming parameter names, not per-site knowledge; dropping them
// collapses the hundreds of range requests of one adaptive stream into one row.
const VOLATILE_PARAMS = new Set([
  "range", "sq", "rn", "rbuf", "bytestart", "byteend", "startbyte", "endbyte",
  "offset", "start", "end", "from", "to", "seg", "segment", "frag", "fragment",
  "chunk", "part", "index", "position", "keepalive", "_"
]);

const store = chrome.storage.session || chrome.storage.local;

function isLicenceUrl(url) {
  const target = String(url || "");
  if (!target) return false;
  if (LICENSE_STRONG.test(target)) return true;
  if (LICENSE_WEAK.test(target)) return !MEDIA_ASSET.test(target);
  return false;
}

// One adaptive stream must be one row. Without this, a two hour film arrives
// as several hundred "candidates" of a few hundred KB each, and they push every
// other media request out of the list - so the picker shows only the small
// self-contained files (typically adverts) and never the feature itself.
function groupKeyFor(url) {
  try {
    const parsed = new URL(String(url));
    const keep = [];
    for (const [name, value] of parsed.searchParams.entries()) {
      if (!VOLATILE_PARAMS.has(name.toLowerCase())) keep.push([name, value]);
    }
    parsed.hash = "";
    parsed.search = "";
    for (const [name, value] of keep) parsed.searchParams.append(name, value);
    return parsed.toString();
  } catch (_) {
    return String(url).split("#")[0];
  }
}

// RFC 7233: "bytes 0-524287/1618087936". The third number is the size of the
// whole resource, which is the only honest number to put in front of a user.
function parseContentRange(value) {
  const match = /bytes\s+(\d+)-(\d+)\/(\d+)/i.exec(String(value || ""));
  if (!match) return null;
  return { first: Number(match[1]), last: Number(match[2]), total: Number(match[3]) };
}

// Step 2: cut the counter off the tail of a segment URL to reach the base
// address the player pulls from, so seg-1.ts ... seg-900.ts collapse into one
// finding instead of 900 kilobyte-sized "candidates". Query strings are
// dropped on purpose: they carry the volatile token, not the identity.
function segmentBase(url) {
  try {
    const parsed = new URL(String(url));
    const parts = parsed.pathname.split("/");
    let last = parts.pop() || "";
    // Split the extension off first: ".m4s" and ".mp4" contain digits, and the
    // counter search would otherwise rewrite those instead of the counter.
    const dot = last.lastIndexOf(".");
    const stem = dot > 0 ? last.slice(0, dot) : last;
    const ext = dot > 0 ? last.slice(dot) : "";
    let cut = false;
    last = stem.replace(/\d+(?=\D*$)/, () => { cut = true; return "*"; }) + ext;
    if (!cut) {
      // Some players number the directory rather than the file.
      for (let index = parts.length - 1; index >= 0; index -= 1) {
        if (/^\d+$/.test(parts[index])) { parts[index] = "*"; break; }
      }
    }
    parts.push(last);
    return parsed.origin + parts.join("/");
  } catch (_) {
    return String(url);
  }
}

function keyFor(tabId) { return `capture_${tabId}`; }

async function getCapture(tabId) {
  const key = keyFor(tabId);
  const value = await store.get(key);
  return value[key] || null;
}

async function putCapture(tabId, capture) {
  await store.set({ [keyFor(tabId)]: capture });
  const count = capture && capture.active ? capture.candidates.length : 0;
  await chrome.action.setBadgeBackgroundColor({ tabId, color: "#2783DE" }).catch(() => {});
  await chrome.action.setBadgeText({ tabId, text: count ? String(Math.min(count, 99)) : "" }).catch(() => {});
}

function responseHeader(headers, name) {
  const found = (headers || []).find((item) => String(item.name).toLowerCase() === name);
  return found ? String(found.value || "") : "";
}

function classify(url, mime) {
  const lower = String(url).toLowerCase();
  const type = String(mime).toLowerCase();
  if (/\.m3u8(?:[?#]|$)/i.test(lower) || type.includes("mpegurl")) return "hls";
  if (/\.mpd(?:[?#]|$)/i.test(lower) || type.includes("dash+xml")) return "dash";
  if (SEGMENT_EXT.test(lower)) return null;
  if (MEDIA_EXT.test(lower) || type.startsWith("video/") || type.startsWith("audio/") || type === "application/mp4") return "progressive";
  return null;
}

function roleOf(kind, mime) {
  if (kind === "hls" || kind === "dash") return "manifest";
  if (String(mime).startsWith("audio/")) return "audio";
  return "video";
}

// Second chance for a manifest that `classify` cannot name from its extension
// or content type. Deliberately conservative: a wrong "hls" here only costs
// one failed parse, but a wrong guess on an ordinary page asset would fill the
// candidate list with junk, so every known non-manifest shape is excluded
// first.
function manifestHint(url, mime) {
  const lower = String(url).toLowerCase();
  const type = String(mime).toLowerCase();
  if (SEGMENT_EXT.test(lower) || NOT_MANIFEST.test(lower)) return null;
  if (type.startsWith("image/") || type.startsWith("font/") || type.startsWith("text/html")) return null;
  const readable = !type || type.includes("mpegurl") || type.includes("dash+xml")
    || type.startsWith("text/") || type.includes("xml") || type === "application/octet-stream";
  if (!readable) return null;
  if (MANIFEST_QUERY.test(lower)) return /mpd|dash/.test(lower) ? "dash" : "hls";
  if (!MANIFEST_NAME.test(lower)) return null;
  return type.includes("dash+xml") || /mpd|dash/.test(lower) ? "dash" : "hls";
}

async function markDrm(tabId, evidence) {
  if (tabId < 0) return;
  const capture = await getCapture(tabId);
  if (!capture || !capture.active) return;
  const text = String(evidence || "encrypted-media").slice(0, 300);
  if (!capture.drmSignals.includes(text)) capture.drmSignals.push(text);
  capture.updatedAt = Date.now();
  await putCapture(tabId, capture);
}

async function noteSegment(tabId, capture, url, size) {
  const base = segmentBase(url);
  const groups = capture.segments || (capture.segments = []);
  let group = groups.find((item) => item.base === base);
  if (!group) {
    if (groups.length >= 12) return;  // a diagnosis, not a request log
    group = { base, count: 0, bytes: 0 };
    groups.push(group);
  }
  group.count += 1;
  group.bytes += Number(size) || 0;
  capture.updatedAt = Date.now();
  await putCapture(tabId, capture);
}

// Step 3: fold in what a frame reports about its own <video>/<audio> element.
// Returns the licence URLs it refused to add, because marking DRM needs an
// await and this has to stay usable from a synchronous loop.
function mergeDomPayload(capture, payload) {
  const outcome = { changed: false, licences: [] };
  const iframe = payload.isTopFrame === false;
  for (const item of (payload.sources || []).slice(0, 24)) {
    const url = String((item && item.url) || "");
    if (!/^https?:/i.test(url)) continue;
    if (isLicenceUrl(url)) { outcome.licences.push(url); continue; }
    const mime = String((item && item.mime) || "");
    const kind = classify(url, mime) || manifestHint(url, mime);
    if (!kind || capture.candidates.some((candidate) => candidate.url === url)) continue;
    capture.candidates.push({
      url, mime, size: 0, kind,
      role: (item && item.role) || roleOf(kind, mime),
      source: iframe ? "iframe" : "page",
      frameUrl: String(payload.frameUrl || "").slice(0, 400)
    });
    outcome.changed = true;
  }
  if (payload.mse) {
    const note = iframe
      ? "The player builds the stream in JavaScript inside an iframe (MediaSource)."
      : "The player builds the stream in JavaScript (MediaSource).";
    capture.playerNotes = capture.playerNotes || [];
    if (!capture.playerNotes.includes(note)) {
      capture.playerNotes = capture.playerNotes.concat([note]).slice(0, 5);
      outcome.changed = true;
    }
  }
  if (outcome.changed) capture.candidates = capture.candidates.slice(-100);
  return outcome;
}

async function recordDomSources(tabId, payload) {
  if (!(tabId >= 0)) return { ok: false };
  const capture = await getCapture(tabId);
  if (!capture || !capture.active) return { ok: false };
  const outcome = mergeDomPayload(capture, payload || {});
  if (outcome.changed) {
    capture.updatedAt = Date.now();
    await putCapture(tabId, capture);
  }
  for (const licence of outcome.licences) {
    await markDrm(tabId, `licence request: ${licence}`);
  }
  return { ok: true, candidates: capture.candidates.length };
}

async function recordResponse(details) {
  if (details.tabId < 0) return;
  const capture = await getCapture(details.tabId);
  if (!capture || !capture.active) return;
  if (isLicenceUrl(details.url)) {
    await markDrm(details.tabId, `licence request: ${details.url}`);
    return;
  }
  const mime = responseHeader(details.responseHeaders, "content-type").split(";", 1)[0].trim().toLowerCase();
  const kind = classify(details.url, mime) || manifestHint(details.url, mime);
  const size = Number(responseHeader(details.responseHeaders, "content-length")) || 0;
  if (!kind && SEGMENT_EXT.test(details.url)) {
    // A single segment is a couple of seconds of video, never the film. Record
    // the stream once, by base address, and keep it out of the candidate list
    // so it can never be queued as if it were the whole video.
    await noteSegment(details.tabId, capture, details.url, size);
    return;
  }
  if (!kind && !MEDIA_MIME.some((prefix) => mime.startsWith(prefix))) return;
  const range = parseContentRange(responseHeader(details.responseHeaders, "content-range"));
  const key = groupKeyFor(details.url);
  const existing = capture.candidates.find((item) => (item.groupKey || item.url) === key);
  if (existing) {
    // Same resource, another byte range. Count it and keep the true total
    // instead of adding a row that claims the film is 300 KB.
    existing.chunks = (existing.chunks || 1) + 1;
    existing.observedBytes = (existing.observedBytes || existing.size || 0) + size;
    if (range) {
      existing.chunked = true;
      if (range.total > (existing.totalBytes || 0)) existing.totalBytes = range.total;
    }
    existing.size = existing.totalBytes || existing.observedBytes || existing.size || 0;
    capture.updatedAt = Date.now();
    await putCapture(details.tabId, capture);
    return;
  }
  capture.candidates.push({
    url: details.url, mime, size: (range && range.total) || size, kind,
    role: roleOf(kind, mime), source: "network", groupKey: key,
    chunks: 1, observedBytes: size,
    totalBytes: range ? range.total : 0, chunked: Boolean(range)
  });
  capture.candidates = capture.candidates.slice(-100);
  capture.updatedAt = Date.now();
  await putCapture(details.tabId, capture);
}

chrome.webRequest.onHeadersReceived.addListener(
  (details) => { recordResponse(details).catch(() => {}); },
  { urls: ["<all_urls>"] },
  ["responseHeaders"]
);
chrome.webRequest.onBeforeRequest.addListener(
  (details) => {
    if (details.tabId >= 0 && isLicenceUrl(details.url)) {
      markDrm(details.tabId, `licence request: ${details.url}`).catch(() => {});
    }
  },
  { urls: ["<all_urls>"] }
);

function installEmeProbe() {
  if (window.__vidpipeEmeProbeInstalled) return;
  window.__vidpipeEmeProbeInstalled = true;
  const original = navigator.requestMediaKeySystemAccess;
  if (!original) return;
  navigator.requestMediaKeySystemAccess = function (keySystem) {
    try {
      window.dispatchEvent(new CustomEvent("__vidpipe_eme_request__", { detail: String(keySystem) }));
    } catch (_) {}
    return original.apply(this, arguments);
  };
}

// Injected into every frame. This is `document.querySelector('video')
// .currentSrc` from the console playbook, minus the manual context switch,
// plus an honest answer when the source is a blob:/MediaSource handle.
function collectMediaElements() {
  const found = [];
  let mse = false;
  for (const node of document.querySelectorAll("video, audio, video source, audio source")) {
    const url = String(node.currentSrc || node.src || "");
    const owner = /^(?:video|audio)$/i.test(node.tagName) ? node : node.parentElement;
    const role = owner && owner.tagName.toLowerCase() === "audio" ? "audio" : "video";
    if (/^https?:/i.test(url)) {
      found.push({ url, mime: String(node.type || ""), role });
      continue;
    }
    if (/^(?:blob|mediasource):/i.test(url)) mse = true;
  }
  const unique = found.filter((item, index, all) =>
    all.findIndex((other) => other.url === item.url) === index);
  return {
    sources: unique.slice(0, 24),
    mse,
    frameUrl: String(location.href).slice(0, 400),
    isTopFrame: window === window.top
  };
}

function serverBase(port) {
  const scheme = "http";
  return `${scheme}://127.0.0.1:${Number(port) || 8677}`;
}

async function bridgeFetch(path, settings, options = {}) {
  const base = serverBase(settings.port);
  let response;
  try {
    response = await fetch(base + path, {
      ...options,
      credentials: "omit",
      headers: {
        "Content-Type": "application/json",
        "X-Vidpipe-Extension": String(settings.code || ""),
        ...(options.headers || {})
      }
    });
  } catch (_) {
    // fetch rejects with no status at all when nothing is listening on the
    // port, and the bare "Failed to fetch" text sent people hunting for a
    // capture problem that did not exist.
    throw new Error(`Vidpipe is not answering on ${base}. Start the app, then press "Test local bridge".`);
  }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = data.user_message || data.error || `HTTP ${response.status}`;
    throw new Error(response.status === 401
      ? `${detail} - copy the pairing code from the Vidpipe window into this popup.`
      : detail);
  }
  return data;
}

async function settings() {
  const value = await chrome.storage.local.get({ port: 8677, code: "" });
  return { port: Number(value.port) || 8677, code: String(value.code || "").trim() };
}

async function startCapture(tabId) {
  const tab = await chrome.tabs.get(tabId);
  const capture = {
    active: true,
    pageUrl: String(tab.url || ""),
    title: String(tab.title || ""),
    candidates: [],
    drmSignals: [],
    segments: [],
    playerNotes: [],
    startedAt: Date.now(),
    updatedAt: Date.now()
  };
  await putCapture(tabId, capture);
  // allFrames: a third-party player lives in an iframe, and that is precisely
  // the case the console recipe has to be repeated by hand for.
  await chrome.scripting.executeScript({
    target: { tabId, allFrames: true },
    world: "MAIN",
    func: installEmeProbe
  }).catch(() => {});
  const domResults = await chrome.scripting.executeScript({
    target: { tabId, allFrames: true },
    world: "MAIN",
    func: collectMediaElements
  }).catch(() => []);
  const licences = [];
  for (const result of (domResults || [])) {
    const outcome = mergeDomPayload(capture, (result && result.result) || {});
    for (const licence of outcome.licences) licences.push(licence);
  }
  await putCapture(tabId, capture);
  for (const licence of licences) {
    await markDrm(tabId, `licence request: ${licence}`);
  }
  return capture;
}

async function sendCapture(tabId, candidateIndex = null) {
  const capture = await getCapture(tabId);
  if (!capture) throw new Error("Start capture first.");
  if (capture.drmSignals.length) throw new Error("DRM or a licence request was detected. Vidpipe will not queue this stream.");
  if (!capture.candidates.length) throw new Error("No media request captured yet. Press Play and try again.");
  const selected = Number.isInteger(candidateIndex)
    ? [capture.candidates[candidateIndex]].filter(Boolean)
    : capture.candidates;
  if (!selected.length) throw new Error("The selected media candidate no longer exists.");
  const config = await settings();
  if (!config.code) throw new Error("Enter the pairing code shown in the Vidpipe GUI.");
  const job = await bridgeFetch("/api/extension/jobs", config, {
    method: "POST",
    body: JSON.stringify({
      page_url: capture.pageUrl,
      title: capture.title,
      candidates: selected,
      drm_signals: capture.drmSignals
    })
  });
  capture.sentJob = job.id;
  capture.sentJobs = [...(capture.sentJobs || []), job.id].slice(-20);
  capture.updatedAt = Date.now();
  await putCapture(tabId, capture);
  return job;
}

async function handle(message, sender) {
  const tabId = Number(message.tabId ?? (sender.tab && sender.tab.id));
  if (message.type === "startCapture") return startCapture(tabId);
  if (message.type === "stopCapture") {
    const capture = await getCapture(tabId);
    if (capture) { capture.active = false; await putCapture(tabId, capture); }
    return capture;
  }
  if (message.type === "captureStatus") return getCapture(tabId);
  if (message.type === "sendCapture") return sendCapture(tabId);
  if (message.type === "sendCandidate") return sendCapture(tabId, Number(message.candidateIndex));
  if (message.type === "jobStatus") {
    return bridgeFetch("/api/extension/jobs/" + encodeURIComponent(message.jobId), await settings());
  }
  if (message.type === "bridgeHealth") return bridgeFetch("/api/extension/health", await settings());
  if (message.type === "domSources") return recordDomSources(tabId, message);
  if (message.type === "emeDetected") {
    await markDrm(tabId, `EME key system: ${message.keySystem || "unknown"}`);
    return { ok: true };
  }
  throw new Error("Unknown extension message.");
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  handle(message || {}, sender)
    .then((result) => sendResponse({ ok: true, result }))
    .catch((error) => sendResponse({ ok: false, error: String(error.message || error) }));
  return true;
});
