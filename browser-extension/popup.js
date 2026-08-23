"use strict";

const $ = (id) => document.getElementById(id);
let tabId = null;

// Two writers, two zones. #message belongs to whatever the user just did - a
// send, a job, a failure. #advice belongs to the refresh timer. They used to
// share one element, so a real error lasted less than one refresh interval.
function show(text, bad = false) {
  const node = $("message");
  node.hidden = false;
  node.className = "message" + (bad ? " bad" : "");
  node.textContent = text;
}

function advise(text, bad = false) {
  const node = $("advice");
  node.className = "advice" + (bad ? " bad" : "");
  node.textContent = text || "";
  node.hidden = !text;
}

async function call(type, fields = {}) {
  const response = await chrome.runtime.sendMessage({ type, tabId, ...fields });
  if (!response || !response.ok) throw new Error((response && response.error) || "Extension worker did not respond.");
  return response.result;
}

async function queueUrl() {
  const values = await chrome.storage.local.get({ port: 8677 });
  return `http://127.0.0.1:${Number(values.port) || 8677}/`;
}

function humanBytes(value) {
  let size = Number(value) || 0;
  if (!size) return "size unknown";
  // Matches cli.human_bytes. Without TB a 2 TB file rendered as "2048 GB".
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  while (size >= 1024 && index < units.length - 1) { size /= 1024; index += 1; }
  return `${size.toFixed(size >= 100 ? 0 : 1)} ${units[index]}`;
}

function candidateName(candidate, index) {
  try {
    const parsed = new URL(candidate.url);
    const name = parsed.pathname.split("/").filter(Boolean).pop();
    return name || parsed.hostname || `Media ${index + 1}`;
  } catch (_) { return `Media ${index + 1}`; }
}

function renderCandidates(candidates) {
  const list = $("candidateList");
  list.innerHTML = "";
  if (!candidates.length) {
    const empty = document.createElement("div");
    empty.className = "candidate-empty";
    empty.textContent = "No media yet. Keep capture running and press Play.";
    list.appendChild(empty);
    return;
  }
  candidates.forEach((candidate, index) => {
    const row = document.createElement("div");
    row.className = "candidate";
    const info = document.createElement("div");
    const title = document.createElement("div");
    title.className = "candidate-title";
    const kind = document.createElement("span");
    kind.className = "kind";
    kind.textContent = String(candidate.kind || candidate.role || "media").toUpperCase();
    const name = document.createElement("strong");
    name.textContent = candidateName(candidate, index);
    title.append(kind, name);
    const meta = document.createElement("div");
    meta.className = "candidate-meta";
    const parts = [candidate.role || "video", humanBytes(candidate.size)];
    // A chunk count is the difference between "this is a 300 KB file" and
    // "this is one byte range of a 1.5 GB stream".
    if (candidate.chunks > 1) {
      parts.push(`${candidate.chunks} ranges`);
    }
    parts.push(candidate.source || "network");
    meta.textContent = parts.join(" · ");
    info.append(title, meta);
    const button = document.createElement("button");
    button.textContent = "Download";
    button.onclick = () => queueDownload(index);
    row.append(info, button);
    list.appendChild(row);
  });
}

// A large file legitimately takes longer than any fixed number of polls, so
// there is no attempt ceiling any more: 80 x 750 ms capped status at ~60 s and
// then claimed the job was "still running" even when it had just finished.
// We follow the job until it ends, the popup closes, or the bridge goes away.
let watchAbort = false;
let watchToken = 0;
window.addEventListener("unload", () => { watchAbort = true; });

function jobDetail(state) {
  const parts = [];
  if (state.level) parts.push(`L${state.level}`);
  if (state.percent !== undefined && state.percent !== null) parts.push(`${state.percent}%`);
  if (state.bytes) parts.push(humanBytes(state.bytes));
  if (state.speed) parts.push(`${humanBytes(state.speed)}/s`);
  return parts.length ? ` · ${parts.join(" · ")}` : "";
}

async function watchJob(job) {
  // Only the newest watcher may write: pressing Download twice left two loops
  // overwriting each other's status line.
  const token = (watchToken += 1);
  show(`Queued as ${job.id}. Waiting for Vidpipe…`);
  const started = Date.now();
  let delay = 500;
  while (!watchAbort && token === watchToken) {
    await new Promise((resolve) => setTimeout(resolve, delay));
    delay = Math.min(Math.round(delay * 1.25), 3000);  // backoff keeps long jobs cheap
    let state;
    try {
      state = await call("jobStatus", { jobId: job.id });
    } catch (error) {
      show(`Lost contact with Vidpipe: ${error.message}. The job may still be running — open ${await queueUrl()} to check.`, true);
      return;
    }
    if (state.status === "done") {
      const name = state.path ? state.path.split(/[\\/]/).pop() : job.id;
      show(`Done: ${name}`);
      return;
    }
    if (state.status === "failed" || state.status === "cancelled") {
      throw new Error((state.error && state.error.user_message) || `Job ${state.status}.`);
    }
    const elapsed = Math.round((Date.now() - started) / 1000);
    let line = `Job ${job.id}: ${state.status}${jobDetail(state)} · ${elapsed}s`;
    if (elapsed >= 60) {
      line += ` — safe to close this popup; open ${await queueUrl()} to watch the queue.`;
    }
    show(line);
  }
}

async function queueDownload(candidateIndex = null) {
  try {
    await saveSettings();
    const job = await call(candidateIndex === null ? "sendCapture" : "sendCandidate",
                           candidateIndex === null ? {} : { candidateIndex });
    await watchJob(job);
  } catch (error) { show(error.message, true); }
}

async function saveSettings() {
  await chrome.storage.local.set({
    port: Number($("port").value) || 8677,
    code: $("code").value.trim()
  });
}

// Show *what* was detected, not just that something was. A bare "DRM detected"
// gives the user no way to tell a genuinely protected stream from a misfire,
// which is the single most common complaint about this gate.
function drmExplanation(signals) {
  const shown = signals.slice(0, 3).map((signal) => String(signal).slice(0, 160));
  const extra = signals.length > shown.length ? ` (+${signals.length - shown.length} more)` : "";
  return `DRM or a licence request was detected, so sending is disabled. `
       + `Signal${shown.length === 1 ? "" : "s"}: ${shown.join(" | ")}${extra}. `
       + `If this is not a subscription service and the video is not protected, run `
       + `"vidpipe why <page url>" for the full evidence and report a false positive.`;
}

// Adaptive players fetch byte ranges, so no single captured URL is the whole
// video. Reassembling those ranges would mean shipping per-site logic, which
// this project deliberately does not do - Level 1 already handles those hosts.
// Saying so is more useful than showing a list the user cannot act on.
function chunkedNote(capture) {
  const items = (capture && capture.candidates) || [];
  const chunked = items.filter((item) => item.chunked || item.chunks > 1);
  if (!chunked.length) return "";
  const biggest = chunked.reduce((best, item) => (item.size > best.size ? item : best), chunked[0]);
  return `This player streams in byte ranges (largest: ${humanBytes(biggest.size)}). `
    + "A single captured range is not the whole video. Paste the page URL into "
    + "Vidpipe instead - Level 1 handles this kind of site properly.";
}

// Step 2 of the capture playbook: a flood of seg-1.ts, seg-2.ts ... means the
// film is streamed. The useful facts are the base address they share and
// whether the manifest itself was seen - not 900 kilobyte-sized rows.
function streamNote(capture) {
  const groups = (capture && capture.segments) || [];
  const notes = (capture && capture.playerNotes) || [];
  const parts = [];
  if (groups.length) {
    const biggest = groups.reduce((best, item) => (item.count > best.count ? item : best), groups[0]);
    parts.push(`Streaming detected: ${biggest.count} segments from ${biggest.base} (${humanBytes(biggest.bytes)} seen).`);
    const manifests = ((capture && capture.candidates) || [])
      .filter((item) => item.kind === "hls" || item.kind === "dash");
    if (!manifests.length) {
      parts.push("The manifest was not captured - players request it once, before playback. "
        + "Reload the page with capture running and press Play from the start, or paste the "
        + "page URL into Vidpipe and let Level 1 handle it.");
    }
  }
  if (notes.length) {
    parts.push(`${notes[0]} There is no direct URL to copy, so the captured network requests are the only usable source.`);
  }
  return parts.join(" ");
}

function render(capture) {
  const candidates = capture ? capture.candidates.length : 0;
  const signals = capture ? capture.drmSignals : [];
  const drm = signals.length;
  $("candidateCount").textContent = String(candidates);
  $("drmCount").textContent = String(drm);
  $("drmCount").className = drm ? "bad" : "";
  $("captureState").textContent = capture && capture.active ? "Capturing — play the video now" : "Capture is stopped";
  $("captureState").className = "status " + (capture && capture.active ? "ok" : "muted");
  $("send").disabled = !capture || !candidates || drm > 0;
  renderCandidates(capture ? capture.candidates : []);
  // This runs from an 800 ms timer, so it writes advice only. The byte-range
  // note comes first, then the more specific streaming note.
  if (drm) {
    advise(drmExplanation(signals), true);
    return;
  }
  advise([chunkedNote(capture), streamNote(capture)].filter(Boolean).join(" "));
}

async function refresh() {
  if (tabId === null) return;
  try { render(await call("captureStatus")); } catch (_) {}
}

async function init() {
  const tabs = await chrome.tabs.query({ active: true, currentWindow: true });
  const tab = tabs[0];
  if (!tab || !tab.id) throw new Error("No active browser tab.");
  tabId = tab.id;
  $("tabTitle").textContent = tab.title || "Untitled tab";
  $("tabUrl").textContent = tab.url || "";
  const values = await chrome.storage.local.get({ port: 8677, code: "" });
  $("port").value = values.port;
  $("code").value = values.code;
  await refresh();
  setInterval(refresh, 800);
  await resumeLastJob();
}

// Reopening the popup used to lose the outcome of the last send, because the
// only place that mentioned it was overwritten by the next refresh. Restore it
// once, from this event rather than from the timer, and follow a live job.
async function resumeLastJob() {
  let capture = null;
  try { capture = await call("captureStatus"); } catch (_) { return; }
  if (!capture || !capture.sentJob) return;
  const id = capture.sentJob;
  show(`Last send: job ${id}.`);
  let state;
  try { state = await call("jobStatus", { jobId: id }); }
  catch (error) { show(`Job ${id} could not be read: ${error.message}`, true); return; }
  if (state.status === "done" || state.status === "failed" || state.status === "cancelled") {
    const detail = (state.error && state.error.user_message) || state.status;
    show(`Job ${id}: ${detail}`, state.status !== "done");
    return;
  }
  watchJob({ id }).catch((error) => show(error.message, true));
}

$("test").onclick = async () => {
  try {
    await saveSettings();
    const result = await call("bridgeHealth");
    $("bridge").textContent = `Connected to Vidpipe ${result.version}`;
    $("bridge").className = "status ok";
  } catch (error) {
    $("bridge").textContent = error.message;
    $("bridge").className = "status bad";
  }
};
$("start").onclick = async () => {
  try { render(await call("startCapture")); show("Capture started. Return to the tab and press Play."); }
  catch (error) { show(error.message, true); }
};
$("stop").onclick = async () => {
  try { render(await call("stopCapture")); } catch (error) { show(error.message, true); }
};
$("send").onclick = async () => {
  await queueDownload(null);
};

init().catch((error) => show(error.message, true));
