// The service owns the recordings. The strip outlives every screen and never knows the selection.
import { link } from "./address.js";
import { get, send } from "./api.js";
import { h, styles } from "./dom.js";
import { redraw } from "./focus.js";
import { mhz, seconds } from "./format.js";
import { anchor, button } from "./parts.js";
import { full } from "./time.js";
import { toast } from "./toast.js";

let box, status, timer, request, update;
const tracked = new Map();
const stopping = new Set();
let checkedAt, received, previous;

export const active = (one) => ["running", "saving"].includes(one.state);
export const processing = (id) => link("live", { filters: { processing: id } });
export const channel = (one) => `${mhz(one.hz)} ${one.mode.toUpperCase()}`;

function elapsed() {
  for (const node of box.querySelectorAll("[role=timer]")) {
    const since = checkedAt - Date.parse(node.dateTime) + performance.now() - received;
    const whole = Math.max(0, Math.floor(since / 1000));
    node.textContent = `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
  }
}

function draw() {
  const key = JSON.stringify([status?.available, ...tracked.values(), ...stopping]);
  if (key === previous) return;
  previous = key;
  box.hidden = !tracked.size;
  if (box.hidden) return;
  styles("screens/live.css");
  redraw(() => box.replaceChildren(...Array.from(tracked.values(), (one) => {
    const { id, radio, began, state, reason } = one;
    const checking = active(one) && !status?.available;
    const running = state === "running" && !checking;
    return h("div", { class: "acts num", "data-key": id },
      h("b", {}, checking ? "Checking recording status" : `Recording: ${state}`),
      h("strong", {}, radio), h("span", {}, channel(one)),
      began && h("span", {}, `Started ${full(began)}`),
      running && began && h("time", { role: "timer", datetime: began }),
      state !== "running" && seconds(one.recorded_s), reason && h("span", {}, reason),
      !checking && one.save_note && h("span", {}, one.save_note),
      h("span", { class: "grow" }),
      anchor("Processing", processing(id), { cls: "btn small" }),
      running && button(`Stop ${radio}`, () => stop(one), { cls: "small danger", disabled: stopping.has(id) }),
      !active(one) && button("Dismiss", () => { tracked.delete(id); draw(); }, { cls: "small" }));
  })));
  elapsed();
}

async function stop(one) {
  stopping.add(one.id);
  draw();
  try {
    const { recording } = await send("POST", `/live/recordings/${encodeURIComponent(one.id)}/stop`);
    if (recording.id === one.id) tracked.set(one.id, recording);
  } catch (error) {
    toast(error.message);
  } finally {
    stopping.delete(one.id);
    refresh();
  }
}

/** Reconcile after an action. Keep the returned recording even if the next request fails. */
export async function refresh(started) {
  if (started) {
    tracked.set(started.id, started);
    draw();
  }
  clearTimeout(timer);
  request?.abort();
  request = new AbortController();
  const signal = AbortSignal.any([request.signal, AbortSignal.timeout(6000)]);
  const current = request;
  let found;
  try {
    found = await get("/live", {}, signal);
    if (found.available) {
      // Status lists only the newest recordings. A missing entry does not mean it ended.
      const ids = new Set([...tracked.keys(), ...found.radios.map((r) => r.recording).filter(Boolean)]);
      for (const id of ids) {
        if (found.recordings.some((one) => one.id === id) || (tracked.has(id) && !active(tracked.get(id)))) continue;
        const { recording } = await get(`/live/recordings/${encodeURIComponent(id)}`, {}, signal);
        found.recordings.push(recording);
      }
    }
  } catch (error) {
    found = { available: false, reason: signal.aborted ? "The radio service did not answer in time." : error.message };
  }
  if (current !== request) return;
  status = found;
  if (found.available) {
    checkedAt = Date.parse(found.checked);
    received = performance.now();
    for (const one of found.recordings) if (active(one) || tracked.has(one.id)) tracked.set(one.id, one);
  }
  draw();
  const busy = [...tracked.values()].some(active);
  if (busy || update || found.available) timer = setTimeout(refresh, busy || update ? 2000 : 15000);
  update?.(status);
}

/** Only Live needs frequent updates while idle. */
export function watch(listener) {
  update = listener;
  if (listener) {
    if (status) listener(status);
    refresh();
  }
}

export default {
  start(element) {
    box = element;
    box.setAttribute("role", "region");
    box.setAttribute("aria-label", "Live recordings");
    new ResizeObserver(() => {
      document.documentElement.style.setProperty("--strip-height", `${box.offsetHeight}px`);
    }).observe(box);
    document.querySelector("#zone").addEventListener("change", () => { previous = null; draw(); });
    setInterval(() => { if (!box.hidden) elapsed(); }, 1000);
    refresh();
  },
};
