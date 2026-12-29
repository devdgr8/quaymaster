// Checks the audit log in the reader's own browser, with the hashing rules of RFC 6962.

import { h, redraw } from "./util.js";

const hex = (bytes) => [...bytes].map((b) => b.toString(16).padStart(2, "0")).join("");
const sha256 = async (...parts) => {
  const all = new Uint8Array(parts.reduce((n, p) => n + p.length, 0));
  let at = 0;
  for (const p of parts) { all.set(p, at); at += p.length; }
  return new Uint8Array(await crypto.subtle.digest("SHA-256", all));
};
const LEAF = Uint8Array.of(0), NODE = Uint8Array.of(1);

export async function rootOf(leaves) {
  if (!leaves.length) return sha256();
  if (leaves.length === 1) return leaves[0];
  let split = 1;
  while (split * 2 < leaves.length) split *= 2;
  const [left, right] = await Promise.all([rootOf(leaves.slice(0, split)), rootOf(leaves.slice(split))]);
  return sha256(NODE, left, right);
}

const memory = {
  get() { try { return JSON.parse(localStorage.getItem("quaymaster.root")); } catch { return null; } },
  set(value) { try { localStorage.setItem("quaymaster.root", JSON.stringify(value)); } catch { /* private window */ } },
};

// Returns sentences, each with a verdict. `remember` is off for recordings: there is only one version.
export async function check(entries, claimed, remember) {
  const text = new TextEncoder();
  const leaves = await Promise.all(entries.map(([, entry]) => sha256(LEAF, text.encode(entry))));
  const root = hex(await rootOf(leaves.slice(0, claimed.size)));
  const found = [[root === claimed.root, root === claimed.root
    ? `All ${claimed.size} entries hash to the root above.`
    : "The entries do not hash to the root the server announced."]];
  if (remember) {
    const seen = memory.get();
    if (seen && seen.origin === location.origin && seen.size > 0) {
      const kept = seen.size <= leaves.length && hex(await rootOf(leaves.slice(0, seen.size))) === seen.root;
      found.push([kept, kept
        ? `The ${seen.size} entries you checked last time are still there, unchanged.`
        : `The first ${seen.size} entries are not the ones you checked last time.`]);
    }
    if (found.every(([ok]) => ok)) memory.set({ origin: location.origin, size: claimed.size, root });
  }
  return found;
}

export function drawAudit(f, load, remember) {
  const place = document.querySelector("#audit > div");
  if (!place.firstChild) {
    const result = h("output");
    const button = h("button", {
      onclick: async () => {
        button.disabled = true;
        try {
          const { size, root, entries } = await load();
          const found = await check(entries, { size, root }, remember);
          result.replaceChildren(...found.map(([ok, line]) => h("p", { class: ok ? "pass" : "fail" }, line)));
        } catch (error) {
          result.replaceChildren(h("p", { class: "fail" }, `Could not check: ${error.message}`));
        }
        button.disabled = false;
      },
    }, "Check it in this browser");
    place.append(h("p", { class: "root" }), button, result);
  }
  redraw(place.firstChild, f.audit, () => [h("b", {}, `${f.audit.size} entries`), `, root ${f.audit.root}`]);
}
