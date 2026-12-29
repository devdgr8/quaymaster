// The harbour chart. Users are on land, the services they reach first are quays, and every further
// call lies one fathom deeper. Layout is computed, so any cluster gets a chart, not only the demo.

import { amount, clock, doing, hideTip, percent, s, set, showTip, h } from "./util.js";

const HULL = "M0-10C4-6 5 0 5 9H-5C-5 0-4-6 0-10z";
const PLATFORM = "M-13-10H13V10H-13zM-6-4H6V4H-6z";
const LAND = 128; // height of the strip of land that carries the journeys

// ---------------------------------------------------------------- layout

export function layout(services, calls) {
  const names = services.map((x) => x.name);
  const kind = new Map(services.map((x) => [x.name, x.kind]));
  const callees = new Map(names.map((n) => [n, []]));
  for (const [a, b] of calls) if (callees.has(a) && callees.has(b)) callees.get(a).push(b);

  // Longest way down from a door. Edges that close a loop are ignored, or depth would never end.
  const state = new Map(), order = [], loops = new Set();
  const visit = (n) => {
    state.set(n, 1);
    for (const m of callees.get(n)) {
      if (state.get(m) === 1) loops.add(`${n}>${m}`);
      else if (!state.has(m)) visit(m);
    }
    state.set(n, 2);
    order.push(n);
  };
  names.forEach((n) => state.has(n) || visit(n));
  const depth = new Map(names.map((n) => [n, 0]));
  for (const n of order.reverse())
    for (const m of callees.get(n))
      if (!loops.has(`${n}>${m}`)) depth.set(m, Math.max(depth.get(m), depth.get(n) + 1));
  const deepest = Math.max(1, ...depth.values());
  for (const n of names) if (["datastore", "external"].includes(kind.get(n))) depth.set(n, deepest);

  const layers = Array.from({ length: deepest + 1 }, () => []);
  for (const n of names) layers[depth.get(n)].push(n);

  // Barycentre sweeps: put every service near the average of its neighbours, down and up again. It
  // is the standard cheap way to have few crossings; having the fewest is NP-hard.
  const near = new Map(names.map((n) => [n, []]));
  for (const [a, b] of calls) if (near.has(a) && near.has(b)) { near.get(a).push(b); near.get(b).push(a); }
  const place = new Map();
  const settle = () => layers.forEach((l) => l.forEach((n, i) => place.set(n, (i + 0.5) / l.length)));
  settle();
  for (let sweep = 0; sweep < 8; sweep++) {
    const rows = sweep % 2 ? [...layers].reverse() : layers;
    for (const row of rows) {
      const pull = new Map(row.map((n) => {
        const around = near.get(n).filter((m) => depth.get(m) !== depth.get(n)).map((m) => place.get(m));
        return [n, around.length ? around.reduce((a, b) => a + b) / around.length : place.get(n)];
      }));
      row.sort((a, b) => pull.get(a) - pull.get(b) || a.localeCompare(b));
      settle();
    }
  }
  return layers.filter((l) => l.length);
}

// ---------------------------------------------------------------- drawing

const contour = (y, seed, width) => {
  const at = (x) => y + 9 * Math.sin(x / 97 + seed) + 6 * Math.sin(x / 41 + 2.3 * seed) + 12 * Math.sin(x / 260 + 0.7 * seed);
  let path = `M-20 ${at(-20).toFixed(1)}`;
  for (let x = 0; x <= width + 40; x += 20) path += `L${x} ${at(x).toFixed(1)}`;
  return path;
};

function rose(x, y, r) {
  const g = s("g", { class: "rose", transform: `translate(${x} ${y})` });
  for (const k of [1, 0.86, 0.62]) g.append(s("circle", { r: r * k, "stroke-width": k === 1 ? 3 : 1.5 }));
  for (let a = 0; a < 360; a += 5) {
    const long = a % 30 === 0;
    g.append(s("path", { d: `M0 ${-r}V${-r * (long ? 0.86 : 0.93)}`, transform: `rotate(${a})`, "stroke-width": long ? 2.5 : 1.2 }));
  }
  for (let a = 0; a < 360; a += 45) {
    const reach = a % 90 ? 0.5 : 0.8;
    g.append(s("path", { d: `M0 ${-r * reach}L${r * 0.09} ${-r * 0.13}H${-r * 0.09}z`, transform: `rotate(${a})`, "stroke-width": 1.5 }));
  }
  return g;
}

const WHY = {
  cpu: (x) => `CPU ${percent(x.cpu ?? 0)}`,
  cost: () => "more work per call",
  mem: (x) => `memory ${percent(x.mem ?? 0)}`,
  conns: (x) => `connections ${percent(x.conns ?? 0)}`,
  latency: (x) => `slow, ${amount(x.latency ?? 0)} ms`,
  own_latency: (x) => `slow, ${amount(x.latency ?? 0)} ms`,
  slow: (x) => `slow, ${amount(x.latency ?? 0)} ms`,
  restarts: () => "restarting",
};
export function condition(x) {
  if (x.health === "silent") return "not answering";
  if (x.health === "failing") return `${percent(x.failing)} failing`;
  if (x.health === "unwell") return (WHY[x.why] ?? (() => (x.errors > 0.005 ? `${percent(x.errors)} errors` : "recovering")))(x);
  return x.load == null ? "" : `${amount(x.load)}/s`;
}

export class Chart {
  constructor(svg, berths) {
    this.svg = svg;
    this.berths = berths;
    this.frame = null;
    this.history = [];
    this.signature = "";
    new ResizeObserver(() => this.frame && this.draw(true)).observe(svg);
  }

  update(frame, history) {
    this.frame = frame;
    this.history = history;
    this.draw(false);
  }

  draw(resized) {
    const f = this.frame, width = this.svg.clientWidth, height = this.svg.clientHeight;
    if (!width) return;
    const signature = f.services.map((x) => x.name).join() + "|" + f.calls.map(([a, b]) => `${a}>${b}`).sort().join();
    if (resized || signature !== this.signature) this.build(width, height, f);
    this.signature = signature;
    this.refresh(f);
  }

  build(width, height, f) {
    set(this.svg, { viewBox: `0 0 ${width} ${height}` });
    const inner = this.berths.clientWidth || width;
    const rows = layout(f.services, f.calls);
    const top = LAND + 62, bottom = height - 84;
    const step = (bottom - top) / Math.max(1, rows.length - 1);
    this.spots = new Map();
    rows.forEach((row, r) => row.forEach((name, i) => {
      const stagger = r && row.length > 2 ? (i % 2 ? 9 : -9) : 0;
      this.spots.set(name, { x: (inner * (i + 0.5)) / row.length, y: top + r * step + stagger, r, room: inner / row.length });
    }));

    const back = s("g");
    back.append(s("rect", { width, height, fill: "var(--deep)" }));
    const bands = ["--tide", "--d1", "--d2", "--d3", "--d4"], depths = [];
    for (let i = 4; i >= 0; i--) {
      const y = i === 0 ? LAND + 12 : top + (i - 0.5) * step;
      if (i > rows.length) continue;
      const line = contour(y, i + 1, width);
      back.append(s("path", { d: `${line}V-20H-20z`, fill: `var(${bands[i]})` }), s("path", { d: line, class: "contour" }));
      if (i && i < rows.length && inner > 700) depths.push(s("text", { class: "soft water", x: 8, y: y + 26 }, i === 1 ? "1 call" : `${i} calls`));
    }
    back.append(s("path", { d: `${contour(LAND, 3, width)}V-20H-20z`, fill: "var(--land)" }));
    back.append(s("path", { d: contour(LAND, 3, width), class: "contour" }));
    back.append(...depths, rose(width - 40, height - 30, Math.min(300, width * 0.42)));

    this.lanes = new Map();
    const lanes = s("g");
    for (const [a, b] of f.calls) {
      const from = this.spots.get(a), to = this.spots.get(b);
      if (!from || !to) continue;
      const y1 = from.y + 14, y2 = to.y - 16, bend = Math.max(24, Math.abs(y2 - y1) * 0.45);
      const path = s("path", { class: "lane", d: `M${from.x} ${y1}C${from.x} ${y1 + bend} ${to.x} ${y2 - bend} ${to.x} ${y2}` });
      this.lanes.set(`${a}>${b}`, path);
      lanes.append(path);
    }

    this.ports = new Map();
    const land = s("g");
    for (const j of f.journeys) {
      const spot = this.spots.get(j.name);
      if (!spot) continue;
      const w = Math.min(190, inner / f.journeys.length - 18), x = spot.x - w / 2;
      const narrow = w < 160; // no room for the name and the number side by side
      const port = {
        x, w, room: narrow ? 52 : 62,
        name: s("text", { class: "port", x, y: 16 }, j.name),
        value: s("text", narrow ? { x, y: 33 } : { x: x + w, y: 16, "text-anchor": "end" }),
        area: s("path", { class: "area" }), trace: s("path", { class: "trace" }),
        limit: s("path", { class: "limit" }),
        label: s("text", { class: "soft", x, y: 108 }, this.ports.size ? "" : `paged above ${percent(f.slo.page_at * (1 - f.slo.objective))}`),
        cross: s("path", { class: "cross", visibility: "hidden" }),
      };
      const hit = s("rect", { x, y: 0, width: w, height: LAND - 24, fill: "transparent" });
      hit.addEventListener("pointermove", (e) => this.readTrace(e, j.name, port));
      hit.addEventListener("pointerleave", () => { hideTip(); set(port.cross, { visibility: "hidden" }); });
      land.append(
        s("path", { class: "pier", d: `M${spot.x - 30} ${LAND - 16}V${LAND + 32}H${spot.x + 30}V${LAND - 16}` }),
        port.area, port.limit, port.trace, s("path", { class: "axis", d: `M${x} 92H${x + w}` }),
        port.name, port.value, port.label, port.cross, hit);
      this.ports.set(j.name, port);
    }

    this.nodes = new Map();
    const nodes = s("g");
    for (const x of f.services) {
      const spot = this.spots.get(x.name);
      const halo = `var(${["--d1", "--d1", "--d2", "--d3", "--d4", "--deep"][Math.min(5, spot.r + 1)]})`;
      const node = {
        ring: s("circle", { class: "ring", r: 0, cy: 0 }),
        hulls: s("g"), count: -1,
        name: s("text", { class: "halo", y: 28, "text-anchor": "middle", "font-weight": 700 }, x.name),
        state: s("text", { class: "halo water state", y: 44, "text-anchor": "middle" }),
        note: s("text", { class: "halo note", y: -46, "text-anchor": "middle" }),
        tag: s("g", { class: "tag", visibility: "hidden" }),
      };
      node.g = s("g", { transform: `translate(${spot.x} ${spot.y})`, tabindex: 0, role: "img" },
        node.ring, node.hulls, node.name, node.state, node.note, node.tag,
        s("rect", { class: "hit", x: -46, y: -22, width: 92, height: 70, rx: 6 }));
      node.g.style.setProperty("--halo", halo);
      for (const type of ["pointermove", "focus"]) node.g.addEventListener(type, (e) => this.readService(e, x.name));
      for (const type of ["pointerleave", "blur"]) node.g.addEventListener(type, hideTip);
      nodes.append(node.g);
      this.nodes.set(x.name, node);
    }
    this.inner = inner;
    this.svg.replaceChildren(back, lanes, land, nodes);
  }

  refresh(f) {
    const incident = f.incidents.find((i) => i.phase !== "resolved");
    const suspect = incident?.ranking[0];
    const blame = new Set();
    if (suspect) {
      const way = suspect.how_it_reaches_users.split(" -> ");
      way.slice(1).forEach((to, i) => { blame.add(`${way[i]}>${to}`); });
    }
    for (const [a, b, rate, errors] of f.calls) {
      const lane = this.lanes.get(`${a}>${b}`);
      const kind = blame.has(`${a}>${b}`) ? " blame" : errors > 0.02 ? " failing" : "";
      if (lane) set(lane, { class: `lane${kind}`, "data-rate": rate });
    }

    const acting = new Map();
    for (const i of f.incidents) for (const a of i.actions) {
      if (["cleared", "applying", "verifying"].includes(a.state)) acting.set(a.service, doing(a.what).split(" " + a.service)[0]);
      if (a.state === "undoing") acting.set(a.service, "undoing it");
      if (a.state === "held") acting.set(a.service, "waiting for you");
    }
    for (const x of f.services) this.refreshNode(x, f, suspect, acting.get(x.name));
    for (const j of f.journeys) this.refreshPort(j, f);
  }

  refreshNode(x, f, suspect, act) {
    const node = this.nodes.get(x.name);
    const total = Math.max(x.replicas ?? 1, x.ready ?? 1), ready = x.ready ?? 1;
    const key = `${total}/${ready}/${x.kind}`;
    if (node.key !== key) {
      node.key = key;
      const gap = 13, fit = Math.max(2, Math.min(8, Math.floor(this.spots.get(x.name).room / gap) - 2));
      const n = Math.min(total, fit), more = total > n ? 10 : 0; // the "+3" takes some room as well
      const hulls = x.kind === "datastore"
        ? [s("path", { class: `hull${ready ? "" : " waiting"}`, d: PLATFORM, "fill-rule": "evenodd" })]
        : Array.from({ length: n }, (_, i) => s("path", {
          class: `hull${i < ready ? "" : " waiting"}`, d: HULL, transform: `translate(${(i - (n - 1) / 2) * gap - more} 0)` }));
      if (total > n) hulls.push(s("text", { class: "halo", x: (n / 2) * gap - more + 3, y: 5 }, `+${total - n}`));
      node.hulls.replaceChildren(...hulls);
      node.half = x.kind === "datastore" ? 13 : (n * gap) / 2;
    }
    const text = condition(x);
    set(node.g, { class: `${x.health} ${x.kind}`, "aria-label": `${x.name}, ${text}` });
    if (node.state.textContent !== text) node.state.textContent = text;

    const accused = suspect?.service === x.name;
    set(node.ring, { r: accused ? Math.max(24, node.half + 13) : 0 });
    const note = accused ? "likely cause" : "";
    if (node.note.textContent !== note) node.note.textContent = note;
    set(node.note, { y: -Math.max(24, node.half + 13) - 7 });

    if (node.act !== act) {
      node.act = act;
      if (act) {
        const label = s("text", { y: 4, "text-anchor": "middle" }, act);
        node.tag.replaceChildren(label);
        const w = node.wide = label.getComputedTextLength() + 18;
        node.tag.prepend(s("rect", { x: -w / 2, y: -11, width: w, height: 22, rx: 11 }));
      }
      const x0 = this.spots.get(x.name).x, over = Math.max(0, node.wide / 2 + 4 - x0) - Math.max(0, x0 + node.wide / 2 + 4 - this.inner);
      set(node.tag, { visibility: act ? "visible" : "hidden", transform: `translate(${act ? over : 0} 62)` });
    }
  }

  refreshPort(j, f) {
    const port = this.ports.get(j.name);
    if (!port) return;
    const column = 1 + f.journeys.findIndex((k) => k.name === j.name);
    const limit = f.slo.page_at * (1 - f.slo.objective);
    const peak = Math.max(0.05, ...this.history.flatMap((row) => row.slice(1)));
    const y = (v) => 92 - (port.room * Math.min(v, peak)) / peak;
    const span = Math.max(1, this.history.length - 1);
    const points = this.history.map((row, i) => `${(port.x + (port.w * i) / span).toFixed(1)} ${y(row[column] ?? 0).toFixed(1)}`);
    if (points.length > 1) {
      set(port.trace, { d: `M${points.join("L")}` });
      set(port.area, { d: `M${points.join("L")}V92H${port.x}z` });
    }
    set(port.limit, { d: `M${port.x} ${y(limit).toFixed(1)}h${port.w}` });
    const over = j.bad > limit;
    const value = `${percent(j.bad)} bad`;
    if (port.value.textContent !== value) port.value.textContent = value;
    set(port.value, { class: over ? "over" : "" });
  }

  readTrace(event, journey, port) {
    if (this.history.length < 2) return;
    const box = this.svg.getBoundingClientRect();
    const share = Math.min(1, Math.max(0, (event.clientX - box.left - port.x) / port.w));
    const row = this.history[Math.round(share * (this.history.length - 1))];
    const column = 1 + this.frame.journeys.findIndex((k) => k.name === journey);
    set(port.cross, { d: `M${port.x + share * port.w} 26V92`, visibility: "visible" });
    const limit = this.frame.slo.page_at * (1 - this.frame.slo.objective);
    showTip(event, [h("b", {}, `${percent(row[column])} of requests bad`),
      `${clock(this.frame.now - row[0])} ago. Someone is paged above ${percent(limit)}.`]);
  }

  readService(event, name) {
    const x = this.frame.services.find((k) => k.name === name);
    if (!x) return;
    const rows = facts(x).map(([k, v]) => [h("dt", {}, k), h("dd", {}, v)]);
    showTip(event, [h("b", {}, x.name), h("dl", {}, rows)]);
  }
}

export function facts(x) {
  return [
    ["requests", x.load, (v) => `${amount(v)}/s`],
    ["errors", x.errors, percent],
    ["failing for callers", x.failing, percent],
    ["mean latency", x.latency, (v) => `${amount(v)} ms`],
    ["CPU", x.cpu, percent],
    ["memory", x.mem, percent],
    ["connections", x.conns, percent],
    ["replicas ready", x.replicas == null ? null : `${x.ready} of ${x.replicas}`, String],
    ["revision", x.revision, String],
    ...Object.entries(x.flags ?? {}).map(([flag, on]) => [flag, on ? "on" : "off", String]),
  ].filter(([, v]) => v != null && v !== "").map(([k, v, show]) => [k, show(v)]);
}
