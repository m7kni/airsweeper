// Catch-up never marks a follow as seen. Scanner choices belong to this tab; played calls to this browser.
import { h } from "./dom.js";
import { mhz } from "./format.js";
import { badge, button } from "./parts.js";
import { toast } from "./toast.js";

const KEY = "airsweeper-viewer-scanner";
const PLAYED = "airsweeper-viewer-played";
const LIMIT = 1000;
const state = { hold: null, avoid: new Map() };
const history = (list) => new Set(Array.isArray(list) ? list.filter((key) => typeof key === "string").slice(-LIMIT) : []);
function readPlayed() {
  try {
    const saved = localStorage.getItem(PLAYED);
    return saved === null ? new Set() : history(JSON.parse(saved));
  } catch {
    return null;
  }
}
let played = readPlayed() || new Set();
let dirty = false;
try {
  const saved = JSON.parse(sessionStorage.getItem(KEY));
  if (saved) {
    Object.assign(state, { hold: saved.hold, avoid: new Map(saved.avoid) });
    if (Array.isArray(saved.heard)) {
      played = history([...saved.heard.filter((key) => !played.has(key)), ...played]);
      savePlayed();
      save();
    }
  }
} catch {
  // Nothing saved, or storage unavailable.
}

globalThis.addEventListener?.("storage", ({ storageArea, key }) => {
  if (key !== PLAYED && key !== null) return;
  try {
    if (storageArea !== localStorage) return;
  } catch {
    return; // The browser refused access; keep the in-memory history.
  }
  if (!dirty) played = readPlayed() || played;
  announce();
});

function savePlayed() {
  try {
    localStorage.setItem(PLAYED, JSON.stringify([...played]));
    dirty = false;
  } catch {
    dirty = true; // Keep the in-memory list.
  }
}

const announce = () => document.dispatchEvent(new CustomEvent("viewer:heard"));

function save() {
  try {
    sessionStorage.setItem(KEY, JSON.stringify({ hold: state.hold, avoid: [...state.avoid] }));
  } catch {
    // Keep using memory when the tab cannot save.
  }
}

const name = ({ key, rec, recording = rec }) => `${key} ${recording}`;
const channel = (call) => call.to?.id || `${call.freq_hz}:${call.slot ?? ""}`;

/** Called only on actual playback, never for a queued item or a failed request. */
export function markPlayed(item) {
  const key = name(item);
  // Merge with a tab that might have played something since our last storage event.
  if (!dirty) played = readPlayed() || played;
  played.delete(key);
  played.add(key);
  if (played.size > LIMIT) played.delete(played.values().next().value);
  savePlayed();
  announce();
}

export const hasPlayed = (item) => played.has(name(item));

/** A marker for a call, or any member of a conversation. */
export function playedMarker(items, signal) {
  const node = h("span", { hidden: true });
  let label;
  const show = () => {
    const heard = items.some(hasPlayed);
    if (heard === !node.hidden) return;
    if (heard) node.append(label ??= badge("Played", { tone: "good", icon: "check" }));
    else label.remove();
    node.hidden = !heard;
  };
  show();
  document.addEventListener("viewer:heard", show, { signal });
  return node;
}

/** Test the deadline when choosing a call, including after a suspended tab wakes. */
export function allowed(call) {
  const id = channel(call);
  if (state.avoid.get(id) <= Date.now()) state.avoid.delete(id);
  return !state.avoid.has(id) && (!state.hold || state.hold === id);
}

/** Temporary controls affect only Play all, never an explicitly chosen single call. */
export function scanner(current, next) {
  const hold = button("Hold", () => {
    const id = channel(current());
    state.hold = state.hold === id ? null : id;
    state.avoid.delete(id);
    save();
    draw();
  }, { cls: "small" });
  const avoid = h("select", { "aria-label": "Avoid", on: { change: () => {
    const minutes = Number(avoid.value);
    if (!minutes) return;
    const id = channel(current());
    if (state.hold === id) state.hold = null;
    state.avoid.set(id, Date.now() + minutes * 60000);
    avoid.value = "";
    save();
    next();
  } } }, h("option", { value: "" }, "Avoid"), [30, 60, 120].map((n) => h("option", { value: n }, `${n} min`)));
  const clear = button("Clear scanner choices", () => {
    state.hold = null;
    state.avoid.clear();
    save();
    draw();
  }, { cls: "small" });
  const label = h("span", { class: "small" });
  const node = h("div", { class: "acts", role: "group", "aria-label": "Scanner" }, label, hold, avoid, clear);
  function draw() {
    const call = current();
    for (const [id, until] of state.avoid) if (until <= Date.now()) state.avoid.delete(id);
    node.hidden = !call && !state.hold && !state.avoid.size;
    clear.hidden = !state.hold && !state.avoid.size;
    hold.hidden = avoid.hidden = !call;
    label.textContent = call ? call.to?.name || call.to?.value || mhz(call.freq_hz) : "";
    hold.setAttribute("aria-pressed", String(Boolean(call && state.hold === channel(call))));
  }
  return { node, draw };
}

/** Read one page at a time. A page of silent calls is not the end of the list. */
export function playAllButton(read, signal, disabled = false, { prefer = true } = {}) {
  const start = button("Play all", async () => {
    start.disabled = true;
    let cursor;
    async function more(stop) {
      while (cursor !== null) {
        const { calls, after } = await read(cursor, stop);
        if (stop.aborted) return [];
        cursor = after;
        if (calls.length) return calls;
      }
      return [];
    }
    try {
      const calls = await more(signal);
      if (signal.aborted) return;
      if (!calls.length) return toast("No calls with sound matched.");
      document.dispatchEvent(new CustomEvent("viewer:play", { cancelable: true, detail: { calls, more, prefer } }));
    } catch (error) {
      if (!signal.aborted) toast(error.message);
    } finally {
      start.disabled = false;
    }
  }, { cls: "small", icon: "play", disabled });
  return start;
}

/** Do not poll for additions while the reader is part-way down a list. */
export function readingList() {
  return scrollY > 0.15 * Math.max(0, document.documentElement.scrollHeight - innerHeight);
}
