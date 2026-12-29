// Starts the bridge from a live server, or from a recording if the page carries one.

import { drawAudit } from "./audit.js";
import { Chart } from "./chart.js";
import { drawFacts, drawLog, drawSlip, drawTable, drawTrust, headline } from "./panels.js";
import { live, recorded } from "./source.js";
import { $ } from "./util.js";

const chart = new Chart($("chart"), $("berths"));
const KEEP = 180; // points of history per journey

let history = [];

function show(frame, me, source) {
  if (frame.history) history = frame.history;
  const last = history.at(-1);
  if (last && frame.now < last[0]) history = [];
  if (!frame.history && (!history.length || frame.now > history.at(-1)[0])) {
    history = [...history, [frame.now, ...frame.journeys.map((j) => j.bad)]].slice(-KEEP);
  }
  const [title, detail] = headline(frame);
  if ($("headline").textContent !== title) $("headline").textContent = title;
  if ($("subline").textContent !== detail) $("subline").textContent = detail;
  drawFacts(frame, source.label(frame));
  chart.update(frame, history);
  drawSlip(frame, me, source.decide);
  drawLog(frame);
  drawTrust(frame);
  drawAudit(frame, source.audit, source.remember);
  drawTable(frame);
}

const recording = $("recording");
if (recording) recorded(recording, show);
else live(show);
