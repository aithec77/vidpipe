#!/usr/bin/env node
/**
 * Guard rail for the GUI page wiring that has no DOM test coverage.
 *
 * index.html is one inline script, so these are contract checks on the
 * source: the speed-limit field must round-trip through both savers and the
 * renderer, the queue must be able to open a finished download, and a job
 * note ("kept the video without the ru subtitles") must have somewhere to
 * appear. A removed id or a dropped key here used to fail silently in the
 * browser.
 *
 * Run it:  node tools/check_ui_page.mjs
 * Exit code 1 means the page wiring regressed.
 */

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const page = readFileSync(join(here, "..", "vidpipe", "ui", "index.html"), "utf8");

let failures = 0;
function truthy(label, value) {
  if (!value) {
    failures += 1;
    console.error(`FAIL  ${label}`);
  }
}
function count(needle) {
  return page.split(needle).length - 1;
}

// --- the speed limit round-trips -------------------------------------------
truthy("the speed-limit field exists", page.includes('id="maxRate"'));
truthy("number inputs are styled like text inputs", page.includes('input[type="number"]'));
truthy("maxRateBytes() is defined and used twice", count("maxRateBytes") >= 3);
truthy(
  "the cap is read by the renderer and written by both savers",
  count("max_bytes_per_second") >= 4
);
truthy("the footer throttle line can show the cap", page.includes('" \\u00b7 cap "'));
truthy(
  "the change listener list includes the new field",
  page.includes('"subLangs", "maxRate"]')
);

// --- a finished download can be opened --------------------------------------
truthy("the queue posts to the open endpoint", page.includes('"/api/jobs/" + job.id + "/open"'));
truthy("Play targets the file", page.includes('{ target: "file" }'));
truthy("Folder targets the folder", page.includes('{ target: "folder" }'));
truthy("the footer can open the output folder", page.includes('"/api/output/open"'));
truthy("the footer has the Open button", page.includes('id="openOutBtn"'));

// --- job notes have somewhere to appear --------------------------------------
truthy("the result cell renders job notes", page.includes("job.result.notes"));
truthy("the demo data exercises the notes line", page.includes('notes: ["Kept the video'));

if (failures) {
  console.error(`ui page check: ${failures} failure(s)`);
  process.exit(1);
}
console.log("ui page check: clean");
