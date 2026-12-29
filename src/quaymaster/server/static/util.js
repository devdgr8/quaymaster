// Small helpers. Everything from the server reaches the page as text nodes or attributes, never as markup.

export const $ = (id) => document.getElementById(id);

export function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (value === true) node.setAttribute(key, "");
    else if (value !== false && value != null) node.setAttribute(key, value);
  }
  node.append(...children.flat().filter((c) => c != null && c !== false));
  return node;
}

const SVG = "http://www.w3.org/2000/svg";

export function s(tag, attrs = {}, ...children) {
  const node = document.createElementNS(SVG, tag);
  set(node, attrs);
  node.append(...children.flat().filter((c) => c != null && c !== false));
  return node;
}

export function set(node, attrs) {
  for (const [key, value] of Object.entries(attrs)) {
    if (node.getAttribute(key) !== String(value)) node.setAttribute(key, value);
  }
  return node;
}

export function percent(x) {
  if (x < 0.00005) return "0%";
  if (x < 0.01) return `${(100 * x).toFixed(2)}%`;
  return x < 0.1 ? `${(100 * x).toFixed(1)}%` : `${Math.round(100 * x)}%`;
}

export const clock = (seconds) => {
  const t = Math.max(0, Math.round(seconds));
  return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
};

export function duration(seconds) {
  const t = Math.max(0, Math.round(seconds));
  const parts = t >= 60 ? [`${Math.floor(t / 60)} min`, t % 60 ? `${t % 60} s` : ""] : [`${t} s`];
  return parts.filter(Boolean).join(" ");
}

export const amount = (x) => (x >= 10 ? Math.round(x).toLocaleString("en") : x.toFixed(1));
export const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);

const VERBS = [
  ["roll back", "rolling back", "rolled back"],
  ["restart", "restarting", "restarted"],
  ["scale", "scaling", "scaled"],
  ["turn on", "turning on", "turned on"],
  ["turn off", "turning off", "turned off"],
];
const inflect = (what, form) => {
  const verb = VERBS.find(([base]) => what.startsWith(base));
  return verb ? verb[form] + what.slice(verb[0].length) : what;
};
export const doing = (what) => inflect(what, 1);
export const done = (what) => inflect(what, 2);

// The three signs a check can carry. Shape says it, colour only repeats it.
export function sign(verdict) {
  const [colour, path] = {
    cleared: ["var(--good)", "M4 8.5 7 11.5 12 5"],
    held: ["var(--note-fill)", "M6 4.5v7M10 4.5v7"],
    refused: ["var(--bad)", "M5 5l6 6M11 5l-6 6"],
  }[verdict];
  return s("svg", { class: "sign", viewBox: "0 0 16 16", role: "img", "aria-label": verdict },
    s("circle", { cx: 8, cy: 8, r: 8, fill: colour }),
    s("path", { d: path, fill: "none", stroke: "#fff", "stroke-width": 2, "stroke-linecap": "round" }));
}

// Redraw a panel only when what it shows has changed, so that focus, selection and scrolling survive.
const shown = new Map();
export function redraw(node, data, draw) {
  const key = JSON.stringify(data);
  if (shown.get(node) === key) return;
  shown.set(node, key);
  node.replaceChildren(...[draw()].flat().filter(Boolean));
}

const tip = $("tip");
export function showTip(event, content) {
  tip.replaceChildren(...content);
  tip.hidden = false;
  const at = event.clientX != null && event.type !== "focus"
    ? { x: event.clientX, y: event.clientY }
    : (({ left, bottom }) => ({ x: left, y: bottom }))(event.target.getBoundingClientRect());
  const box = tip.getBoundingClientRect();
  tip.style.left = `${Math.max(8, Math.min(at.x + 14, innerWidth - box.width - 8))}px`;
  tip.style.top = `${at.y + 18 + box.height > innerHeight ? at.y - box.height - 12 : at.y + 18}px`;
}
export const hideTip = () => { tip.hidden = true; };
