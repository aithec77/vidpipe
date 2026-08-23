"use strict";

// This isolated content script has two narrow jobs.
//
//   1. Forward the MAIN-world EME probe's key-system name, so a licence
//      handshake still stops the capture.
//   2. Report which media element *this frame* is playing. That is the
//      automated form of typing
//        document.querySelector('video').currentSrc
//      into the console: because the manifest declares all_frames, every
//      iframe reports for itself and nobody has to switch the console
//      execution context from `top` to the player frame by hand.
//
// It never reads cookies, storage, form fields or authorization headers, and
// it never sends page data anywhere except this extension's own worker.

window.addEventListener("__vidpipe_eme_request__", (event) => {
  const keySystem = String(event.detail || "encrypted-media").slice(0, 200);
  chrome.runtime.sendMessage({ type: "emeDetected", keySystem }).catch(() => {});
});

const SCAN_LIMIT = 24;
const MEDIA_TAGS = /^(?:video|audio)$/i;

function scan() {
  const sources = [];
  let mse = false;
  const nodes = document.querySelectorAll("video, audio, video source, audio source");
  for (const node of Array.prototype.slice.call(nodes, 0, SCAN_LIMIT)) {
    const url = String(node.currentSrc || node.src || "");
    const owner = MEDIA_TAGS.test(node.tagName) ? node : node.parentElement;
    const role = owner && owner.tagName.toLowerCase() === "audio" ? "audio" : "video";
    if (/^https?:/i.test(url)) {
      if (!sources.some((item) => item.url === url)) {
        sources.push({ url: url.slice(0, 8192), mime: String(node.type || ""), role });
      }
      continue;
    }
    // blob:/MediaSource means JavaScript feeds the bytes to the player. There
    // is no URL a downloader could use, so report the situation instead of
    // staying silent and letting the user think capture is broken.
    if (/^(?:blob|mediasource):/i.test(url)) mse = true;
  }
  return {
    sources,
    mse,
    frameUrl: String(location.href).slice(0, 400),
    isTopFrame: window === window.top
  };
}

function report() {
  let payload;
  try {
    payload = scan();
  } catch (_) {
    return;
  }
  if (!payload.sources.length && !payload.mse) return;
  chrome.runtime.sendMessage({ type: "domSources", ...payload }).catch(() => {});
}

// A player usually attaches its source only after play() is pressed, so watch
// for the events that mean "a source exists now" instead of scanning once.
// Media events do not bubble, hence the capture phase.
for (const type of ["loadedmetadata", "loadeddata", "playing", "durationchange"]) {
  window.addEventListener(type, (event) => {
    const node = event.target;
    if (!node || !MEDIA_TAGS.test(String(node.tagName || ""))) return;
    report();
  }, true);
}

document.addEventListener("DOMContentLoaded", report);
window.addEventListener("load", report);

// Answer an explicit request from the popup/worker for frames that were
// already playing before capture started.
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || message.type !== "scanFrame") return undefined;
  let payload = { sources: [], mse: false, frameUrl: "", isTopFrame: window === window.top };
  try {
    payload = scan();
  } catch (_) {}
  sendResponse({ ok: true, ...payload });
  return true;
});
