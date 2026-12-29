// The papers on top of the chart, and the records below it.

import { facts } from "./chart.js";
import { $, capital, clock, doing, done, duration, h, percent, redraw, sign } from "./util.js";

const open = (f) => f.incidents.find((i) => i.phase !== "resolved");
const list = (names) => names.length < 3 ? names.join(" and ") : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;

// ---------------------------------------------------------------- the one sentence that matters

export function headline(f) {
  const lost = Object.keys(f.sources_down ?? {}).map(capital);
  if (f.blind) return ["Monitoring has gone dark", `${lost.length ? `${list(lost)} cannot be reached. ` : ""}Nothing is cleared while nobody can see what it would do.`];
  const i = open(f);
  if (!i) {
    const last = f.incidents[0];
    if (last?.resolved_at && f.now - last.resolved_at < 240) {
      const kept = last.actions.filter((a) => a.state === "kept");
      const took = duration(last.resolved_at - last.onset);
      const how = kept.length ? `${capital(list(kept.map((a) => done(a.what))))}, and users are fine` : "Users are fine again";
      return [how, `From the first bad request to all clear in ${took}, including the time spent proving that the change helped.`];
    }
    return ["All quiet in the harbour", `${f.services.length} services, and every user journey is inside its objective.`];
  }
  const hurt = i.journeys.length ? capital(list(i.journeys)) : "";
  const trouble = hurt ? `${hurt} ${i.journeys.length > 1 ? "are" : "is"} failing users` : `${capital(list(i.services.slice(0, 2)))} ${i.services.length > 1 ? "are" : "is"} heading for trouble`;
  const suspect = i.ranking[0];
  const action = i.actions.at(-1);
  const calm = i.journeys.length > 0 && f.journeys.every((j) => j.bad <= f.slo.page_at * (1 - f.slo.objective));
  // The strongest reason, and the change that came before it if there was one. The slip has the rest.
  const why = suspect && [...new Set([suspect.reasons[0], suspect.reasons.find((r) => r.startsWith("changed"))])];
  const because = suspect ? `${capital(suspect.service)} ${why.filter(Boolean).join(", ")}.` : "";
  if (action?.state === "held") return [`${capital(action.what)}? A person has to decide`, `${trouble}. ${because}`];
  if (["cleared", "applying"].includes(action?.state)) return [`${trouble}. ${capital(doing(action.what))}`, because];
  if (action?.state === "verifying") return [`${capital(done(action.what))}. Checking that it helped`, "It is undone by itself if users are not better off soon."];
  if (action?.state === "undoing") return ["That did not help, so it is being undone", capital(action.note)];
  if (calm && action?.state === "kept") return [`${capital(done(action.what))}, and users are fine again`, "Keeping watch a little longer before this is called over."];
  if (i.phase === "escalated") return ["This one needs a person", capital(i.summary)];
  if (suspect) return [`${trouble}, and ${suspect.service} is the likely cause`, because];
  return [trouble, i.journeys.length ? "Looking for the service that is sick by itself, not for the one that complains." : "Users feel nothing yet."];
}

// ---------------------------------------------------------------- the clearance slip

const COURSE = {
  held: ["proposed", "waiting", "", ""],
  refused: ["proposed", "refused"],
  denied: ["proposed", "a person said no"],
  expired: ["proposed", "withdrawn"],
  cleared: ["checked", "applying", "watching", "kept"],
  applying: ["checked", "applying", "watching", "kept"],
  verifying: ["checked", "applied", "watching", "kept"],
  kept: ["checked", "applied", "watched", "kept"],
  undoing: ["checked", "applied", "did not help", "undoing"],
  undone: ["checked", "applied", "did not help", "undone"],
  stale: ["checked", "changed by someone else"],
  failed: ["checked", "needs a person"],
};
const NOW = { held: 1, refused: 1, denied: 1, expired: 1, cleared: 1, applying: 1, verifying: 2, kept: 3, undoing: 3, undone: 3, stale: 1, failed: 1 };
const FINAL = { kept: "good", refused: "off", denied: "off", expired: "off", undone: "off", stale: "off", failed: "off" };

function course(a) {
  return h("ol", { class: "course" }, COURSE[a.state].filter(Boolean).map((step, n) =>
    h("li", { class: n < NOW[a.state] ? "done" : n === NOW[a.state] ? `now ${FINAL[a.state] ?? ""}` : "" }, step)));
}

function slip(a, incident, me, decide) {
  const blocking = a.checks.filter(([, verdict]) => verdict !== "cleared");
  const facts = a.evidence.map((id) => incident.evidence[id]).filter(Boolean);
  const stamp = !a.decided_by ? [a.verdict, capital(a.verdict)] : a.state === "denied" ? ["refused", "Denied"]
    : a.state === "refused" ? ["refused", "Refused"] : ["cleared", "Approved"];
  const buttons = a.state === "held" && h("div", { class: "ask" },
    h("button", { class: "main", disabled: me.role !== "operator", onclick: () => decide(a.id, true) }, "Approve"),
    h("button", { disabled: me.role !== "operator", onclick: () => decide(a.id, false) }, "Say no"),
    me.role !== "operator" && h("span", { class: "quiet" }, me.why));
  return [
    h("div", { class: "slip-top" }, h("h2", {}, capital(a.what)), h("span", { class: `stamp ${stamp[0]}` }, stamp[1])),
    h("p", { class: "reason" }, `${capital(a.reason || "no reason given")}.`),
    h("p", { class: "quiet" }, `Asked for by ${a.agent}`, a.decided_by && `, decided by ${a.decided_by}`, a.note && a.state !== "kept" && `. ${capital(a.note)}`),
    course(a),
    blocking.length > 0 && h("ul", { class: "blocks" }, blocking.map(([, verdict, detail]) => h("li", {}, sign(verdict), capital(detail)))),
    buttons,
    h("h3", {}, `${a.checks.length - blocking.length} of ${a.checks.length} checks passed`),
    h("ul", { class: "checks" }, a.checks.map(([name, verdict, detail]) => h("li", { title: detail }, sign(verdict), name.replace("_", " ")))),
    h("details", {}, h("summary", {}, "What each check found, and the evidence"),
      h("dl", {}, a.checks.map(([name, , detail]) => [h("dt", {}, capital(name.replace("_", " "))), h("dd", {}, detail)]),
        h("dt", {}, "Evidence cited"), facts.map((text) => h("dd", {}, text)))),
  ];
}

function suspects(i) {
  return [
    h("h2", {}, "Who did it?"),
    h("ul", { class: "suspects" }, i.ranking.slice(0, 3).map((r) => {
      const fill = h("i");
      fill.style.width = `${Math.max(1, 100 * r.share_of_suspicion)}%`;
      return h("li", {}, h("p", {}, h("b", {}, r.service), percent(r.share_of_suspicion)), h("div", { class: "bar" }, fill), h("span", {}, r.reasons.join(", ")));
    })),
  ];
}

export function drawSlip(f, me, decide) {
  const i = open(f) ?? f.incidents.find((x) => x.actions.length);
  const action = i?.actions.at(-1);
  redraw($("slip"), [action, i?.actions.length, i?.phase, action ? 0 : i?.ranking, me], () => {
    if (!i) return [h("h2", {}, "Nothing to clear"), h("p", {}, "When an agent wants to change production, its request lands here with twelve checks against live data.")];
    if (!action) {
      if (i.phase === "escalated") return [h("h2", {}, "Handed to a person"), h("p", { class: "reason" }, capital(i.summary)), ...(i.ranking.length ? suspects(i) : [])];
      return i.ranking.length ? suspects(i) : [h("h2", {}, "Investigating"), h("p", {}, `${capital(f.agent)} is reading metrics, logs, changes and the call graph.`)];
    }
    const earlier = i.actions.slice(0, -1).reverse();
    return [
      ...slip(action, i, me, decide),
      earlier.length > 0 && h("h3", {}, "Before that"),
      earlier.length > 0 && h("ul", { class: "earlier" }, earlier.slice(0, 5).map((a) => {
        const why = a.note || a.checks.filter(([, v]) => v !== "cleared").map(([, , detail]) => detail).join("; ");
        return h("li", {}, `${capital(a.what)}: ${a.state}${why ? `. ${capital(why)}` : ""}`);
      })),
    ];
  });
}

// ---------------------------------------------------------------- the log

export function drawLog(f) {
  const i = open(f) ?? f.incidents[0];
  redraw($("log"), [i?.id, i?.events], () => {
    if (!i) return [h("h2", {}, "Ship's log"), h("p", { class: "quiet" }, "Empty. Nothing has gone wrong yet.")];
    return [
      h("h2", {}, "Ship's log"),
      h("p", { class: "quiet" }, "Time since the trouble began, newest first"),
      h("ol", { tabindex: 0 }, i.events.toReversed().map(([ts, kind, text]) => h("li", {},
        h("time", {}, clock(ts - i.onset)), h("span", {}, sentence(kind, text))))),
    ];
  });
}

const asks = (t) => t.replace(": ", " asks to ");
const LOG = {
  "action.cleared": (t) => `${asks(t)}: cleared`,
  "action.held": (t) => `${asks(t)}: held`,
  "action.refused": (t) => `${asks(t)}: refused`,
  "action.verifying": (t) => `${t}: done, now watching`,
  "action.kept": (t) => `${t}`,
  "action.undone": (t) => `undone: ${t}`,
};
const sentence = (kind, text) => capital((LOG[kind] ?? ((t) => t))(text));

// ---------------------------------------------------------------- records

export function drawTrust(f) {
  const place = document.querySelector("#trust .scroll");
  redraw(place, f.trust, () => f.trust.length === 0
    ? h("p", { class: "quiet" }, "No agent has asked for anything yet.")
    : table(["Agent", "Action", "Worked", "Earned", "Acts alone"], f.trust.map((r) =>
      [r.agent, r.kind.replace("_", " "), `${r.good} of ${r.total}`, r.earned.toFixed(2),
        { granted: "yes, by policy", earned: "yes, earned it" }[r.acts_alone] ?? "asks a person"]), [2, 3]));
}

export function drawTable(f) {
  const columns = ["requests", "errors", "failing for callers", "mean latency", "CPU", "memory", "connections", "replicas ready"];
  redraw(document.querySelector("#table .scroll"), f.services, () => table(["Service", "Health", ...columns.map(capital), "Revision"],
    f.services.map((x) => {
      const known = Object.fromEntries(facts(x));
      return [x.name, x.health, ...columns.map((c) => known[c] ?? ""), x.revision ?? ""];
    }), columns.map((_, n) => n + 2)));
}

function table(head, rows, numeric) {
  const cell = (tag) => (text, n) => h(tag, { class: numeric.includes(n) ? "n" : null }, String(text));
  return h("table", {}, h("thead", {}, h("tr", {}, head.map(cell("th")))), h("tbody", {}, rows.map((r) => h("tr", {}, r.map(cell("td"))))));
}

export function drawFacts(f, extra) {
  const text = [`Investigator: ${f.agent}`, f.leading ? "" : "on standby", extra].filter(Boolean).join(" · ");
  if ($("facts").textContent !== text) $("facts").textContent = text;
}
