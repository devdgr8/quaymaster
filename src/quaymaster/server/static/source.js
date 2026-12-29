// Where frames come from: a running server, or a recording.

import { $, clock, h, redraw } from "./util.js";

// ---------------------------------------------------------------- live

const TOKEN = "quaymaster.token";
const token = {
  // The link carries the token after '#', which never leaves the browser. Take it out of the address
  // bar at once, so that it does not end up in a screenshot or the history.
  take() {
    if (location.hash.startsWith("#qm_")) {
      sessionStorage.setItem(TOKEN, location.hash.slice(1));
      history.replaceState(null, "", location.pathname);
    }
    return sessionStorage.getItem(TOKEN) ?? "";
  },
  keep: (value) => sessionStorage.setItem(TOKEN, value),
  drop: () => sessionStorage.removeItem(TOKEN),
};

export async function live(show) {
  let secret = token.take(), me = { role: "", why: "Only an operator can decide." }, wait = 1000;

  const call = async (method, path, body) => {
    const answer = await fetch(path, {
      method,
      headers: { Authorization: `Bearer ${secret}`, ...(body && { "Content-Type": "application/json" }) },
      body: body && JSON.stringify(body),
    });
    if (!answer.ok) {
      const detail = (await answer.json().catch(() => ({}))).detail ?? answer.statusText;
      throw Object.assign(new Error(typeof detail === "string" ? detail : detail.join("; ")), { status: answer.status });
    }
    return answer;
  };
  const complain = (error) => { $("subline").textContent = error.message; };

  const source = {
    remember: true,
    label: (f) => (f.demo ? `demo shop, ${f.demo.speed}× real time` : "live"),
    decide: (id, approve) => call("POST", `/v1/actions/${id}/decision`, { approve }).catch(complain),
    audit: async () => {
      const first = await (await call("GET", "/v1/audit?limit=1000")).json();
      while (first.entries.length < first.size) {
        const more = await (await call("GET", `/v1/audit?limit=1000&start=${first.entries.length}`)).json();
        first.entries.push(...more.entries);
      }
      return first;
    },
  };

  for (;;) {
    try {
      me = { ...me, ...(await (await call("GET", "/v1/me")).json()) };
      const answer = await call("GET", "/v1/events");
      wait = 1000;
      const reader = answer.body.pipeThrough(new TextDecoderStream()).getReader();
      let rest = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        const parts = (rest + value).split("\n\n");
        rest = parts.pop();
        const frame = JSON.parse(parts.at(-1)?.slice(6) || "null"); // only the newest matters
        if (frame) {
          show(frame, me, source);
          if (frame.demo) drawFaults(frame.demo, call, complain);
        }
      }
    } catch (error) {
      if (error.status === 401 || error.status === 403) {
        token.drop();
        secret = await askForToken(error);
        token.keep(secret);
        continue;
      }
      $("headline").textContent = "The bridge has lost contact";
      $("subline").textContent = "Trying again. Production is not affected: without Quaymaster, agents simply cannot act.";
    }
    await new Promise((r) => setTimeout(r, wait * (0.5 + Math.random())));
    wait = Math.min(15000, wait * 2);
  }
}

function askForToken(error) {
  $("headline").textContent = "Who is on the bridge?";
  $("subline").textContent = error.status === 401 ? "Paste an access token, or open the link that the server printed when it started." : error.message;
  return new Promise((resolve) => {
    const field = h("input", { type: "password", id: "token", autocomplete: "off", "aria-label": "Access token" });
    $("controls").replaceChildren(h("form", { class: "strip", onsubmit: (e) => {
      e.preventDefault();
      $("controls").replaceChildren();
      resolve(field.value.trim());
    } }, field, h("button", { class: "main" }, "Come aboard")));
  });
}

function drawFaults(demo, call, complain) {
  redraw($("controls"), [demo.active, demo.agent, demo.ask_first], () => {
    const post = (path) => () => call("POST", path).catch(complain);
    const crew = { playbook: "The playbook investigates", claude: "Claude investigates", reckless: "A reckless agent investigates" };
    const who = h("select", { id: "agent", "aria-label": "Who investigates", onchange: () => post(`/v1/demo/agent/${who.value}`)() },
      demo.agents.map((name) => h("option", { value: name, selected: name === demo.agent }, crew[name] ?? name)));
    return h("div", { class: "strip demo" },
      who,
      h("button", { "aria-pressed": String(demo.ask_first), onclick: post(`/v1/demo/ask-first/${!demo.ask_first}`) }, "Ask me first"),
      h("button", { onclick: post("/v1/demo/reset") }, "Calm the sea"),
      h("div", { class: "scroll" }, demo.faults.map((x) => h("button", {
        title: x.story, class: "fault", "aria-pressed": String(demo.active.includes(x.name)), onclick: post(`/v1/demo/break/${x.name}`) }, x.title))));
  });
}

// ---------------------------------------------------------------- recorded

export async function recorded(node, show) {
  const packed = Uint8Array.from(atob(node.textContent.trim()), (c) => c.charCodeAt(0));
  const stream = new Blob([packed]).stream().pipeThrough(new DecompressionStream("gzip"));
  const stories = JSON.parse(await new Response(stream).text());
  const me = { role: "viewer", why: "This is a recording, so the decision was already made." };
  const quiet = matchMedia("(prefers-reduced-motion: reduce)").matches;
  let story = stories[0], at = 0, playing = !quiet, frames = [];

  const slider = h("input", { type: "range", id: "time", min: 0, "aria-label": "Time", oninput: () => { at = +slider.value; draw(); } });
  const play = h("button", { class: "main", id: "play", onclick: () => {
    if (at >= frames.length - 1) at = 0;
    playing = !playing || at === 0;
    draw();
  } });
  const time = h("output", { for: "time" });
  const pick = h("select", { id: "story", "aria-label": "Recorded incident", onchange: () => open(stories[pick.selectedIndex]) },
    stories.map((x) => h("option", {}, x.title)));
  $("controls").replaceChildren(h("div", { class: "strip replay" }, pick, play, slider, time));

  const source = {
    remember: false,
    label: () => "recording of a simulated shop",
    decide: () => {},
    audit: async () => story.audit,
  };

  function open(next) {
    story = next;
    frames = unpack(story.frames);
    at = 0;
    slider.max = frames.length - 1;
    playing = !quiet;
    draw();
  }

  function draw() {
    const frame = frames[at];
    frame.history = frames.slice(Math.max(0, at - 179), at + 1).map((f) => [f.now, ...f.journeys.map((j) => j.bad)]);
    show(frame, me, source);
    if (at < story.quiet) $("subline").textContent = story.intro;
    slider.value = at;
    time.textContent = `${clock(frame.now - frames[0].now)} of ${clock(frames.at(-1).now - frames[0].now)}`;
    play.textContent = playing && at < frames.length - 1 ? "Pause" : at >= frames.length - 1 ? "Play again" : "Play";
  }

  open(story);
  setInterval(() => {
    if (!playing || document.hidden) return;
    if (at < frames.length - 1) { at += 1; draw(); } else { playing = false; draw(); }
  }, 450);
}

// Every frame but the first holds only the top-level parts that changed.
export function unpack(frames) {
  let whole = {};
  return frames.map((change) => (whole = { ...whole, ...change }));
}
