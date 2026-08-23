#!/usr/bin/env node
/**
 * Guard rail for the popup's two message zones.
 *
 * One field report carried two independent defects with a single symptom: an
 * HLS capture showed "There is no direct URL to copy" on a white block that
 * could only be read by selecting the text, and the real error was gone.
 *
 *   1. .message set a background and no text colour, so a dark OS theme
 *      inherited near-white body text on a near-white panel.
 *   2. render() runs from an 800 ms timer and wrote advisory notes into the
 *      same element that held the result of a button press, so an error was
 *      readable for less than one second before an unrelated note replaced it.
 *
 * Run it:  node tools/check_popup_messages.mjs
 * Exit code 1 means the popup can hide an error again.
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const here = dirname(fileURLToPath(import.meta.url));
const root = join(here, "..", "browser-extension");
const css = readFileSync(join(root, "popup.css"), "utf8");
const html = readFileSync(join(root, "popup.html"), "utf8");
const source = readFileSync(join(root, "popup.js"), "utf8");

let failures = 0;
function fail(label, extra) {
  failures += 1;
  console.error(extra ? `FAIL  ${label}\n      ${extra}` : `FAIL  ${label}`);
}
function check(label, actual, expected) {
  if (JSON.stringify(actual) !== JSON.stringify(expected)) {
    fail(label, `expected ${JSON.stringify(expected)}\n      actual   ${JSON.stringify(actual)}`);
  }
}
function truthy(label, value) {
  if (!value) fail(label);
}

// --- rule 1: a panel with its own background states its own text colour -----
function ruleFor(text, selector) {
  const start = text.indexOf(selector + " {");
  if (start < 0) return "";
  return text.slice(start, text.indexOf("}", start));
}
for (const selector of [".message", ".message.bad", ".advice", ".advice.bad"]) {
  const rule = ruleFor(css, selector);
  if (!rule) { fail(`${selector} is missing from popup.css`); continue; }
  truthy(`${selector} states its own text colour`, rule.includes(" color:"));
}
const dark = css.slice(css.indexOf("@media (prefers-color-scheme: dark)"));
truthy("the dark scheme restates the message colours", ruleFor(dark, ".message").includes(" color:"));
truthy("the dark scheme restates the advice colours", ruleFor(dark, ".advice").includes(" color:"));
truthy("popup.html has a separate zone for advice", html.includes("id=\"advice\""));

// --- rule 2: the refresh timer never overwrites the result of an action -----
function element(id) {
  return {
    id,
    textContent: "",
    className: "",
    innerHTML: "",
    hidden: false,
    disabled: false,
    value: "",
    onclick: null,
    children: [],
    append(...kids) { this.children.push(...kids); },
    appendChild(kid) { this.children.push(kid); return kid; }
  };
}

const elements = {};
for (const id of ["message", "advice", "candidateList", "candidateCount", "drmCount",
                  "captureState", "send", "tabTitle", "tabUrl", "port", "code",
                  "bridge", "test", "start", "stop"]) {
  elements[id] = element(id);
}

const sandbox = {
  document: {
    getElementById: (id) => elements[id] || (elements[id] = element(id)),
    createElement: (tag) => element(tag),
    addEventListener: () => {}
  },
  window: { addEventListener: () => {} },
  console,
  URL,
  setTimeout,
  setInterval: () => 0,
  clearInterval: () => {},
  chrome: {
    tabs: { query: async () => [{ id: 7, title: "Film", url: "https://example.com/watch" }] },
    storage: { local: { get: async (defaults) => ({ ...defaults }), set: async () => {} } },
    runtime: { sendMessage: async () => ({ ok: true, result: null }) }
  }
};

const context = vm.createContext(sandbox);
vm.runInContext(source, context, { filename: "popup.js" });
await new Promise((resolve) => setTimeout(resolve, 20));  // let init() settle

const { show, render } = context;
if (typeof show !== "function" || typeof render !== "function") {
  fail("popup.js no longer exposes show()/render()");
  process.exit(1);
}

const hls = {
  active: true,
  candidates: [{
    url: "https://cdn.example.com/hls/master.m3u8",
    kind: "hls",
    mime: "application/vnd.apple.mpegurl",
    size: 0,
    role: "video",
    source: "network"
  }],
  drmSignals: [],
  segments: [{ base: "https://cdn.example.com/hls/seg-*.ts", count: 412, bytes: 980000 }],
  playerNotes: ["The player builds the stream in JavaScript (MediaSource)."]
};

const refusal = "Vidpipe returned 403: nothing was queued.";
show(refusal, true);
render(hls);
check("a refresh does not overwrite the action result", elements.message.textContent, refusal);
truthy("the refusal keeps its error styling", elements.message.className.includes("bad"));
truthy("the MediaSource note lands in the advice zone", elements.advice.textContent.includes("MediaSource"));
truthy("advice is visible when there is advice", elements.advice.hidden === false);
truthy("an HLS manifest keeps Send enabled", elements.send.disabled === false);
truthy("a captured manifest is not reported as missing",
       !elements.advice.textContent.includes("The manifest was not captured"));

render({ ...hls, drmSignals: ["licence request: https://example.com/widevine/license"] });
truthy("a licence signal disables Send", elements.send.disabled === true);
truthy("the DRM explanation is advice, not the action result",
       elements.advice.textContent.startsWith("DRM"));
check("the action result survives a DRM refresh", elements.message.textContent, refusal);

render({ ...hls, candidates: [], playerNotes: [] });
truthy("segments without a manifest still say what to do",
       elements.advice.textContent.includes("The manifest was not captured"));
truthy("no candidates disables Send", elements.send.disabled === true);

render({ active: true, candidates: [], drmSignals: [], segments: [], playerNotes: [] });
check("a page with nothing to say shows no advice", elements.advice.textContent, "");
truthy("an empty advice zone is hidden", elements.advice.hidden === true);
check("even then the action result stands", elements.message.textContent, refusal);

if (failures) {
  console.error(`popup message check: ${failures} failure(s)`);
  process.exit(1);
}
console.log("popup message check: clean");
