import { $, h } from "../core/dom.js";
import { button } from "../core/parts.js";
import { toast } from "../core/toast.js";
import { socketFor } from "./live-plot.js";

// The page owns the mix. A screen only watches it while visible.
const tracks = new Map();
let dock, archive, observer, solo;
export const changes = new EventTarget();
const notify = () => changes.dispatchEvent(new Event("change"));
const key = (radio, slot) => `${radio}:${slot}`;
export const hearing = (radio, slot = 0) => tracks.has(key(radio, slot));
export const audible = () => [...tracks.values()].filter((t) => t.playing && !t.muted && (!solo || t === solo)).map((t) => t.label);

function volumes() {
  for (const t of tracks.values()) {
    const muted = t.muted || (solo && solo !== t);
    const target = muted ? 0 : archive.paused ? 1 : 0.12;
    t.gain.gain.setTargetAtTime(target, t.context.currentTime, 0.015);
    t.row.dataset.level = muted ? "muted" : archive.paused ? "live" : "ducked";
    t.mute.setAttribute("aria-pressed", String(t.muted));
    t.solo.setAttribute("aria-pressed", String(t === solo));
  }
  notify();
}

function mount() {
  if (dock) return;
  const player = $("#player");
  archive = $("audio", player);
  dock = h("div", { class: "live-mix", role: "group", "aria-label": "Live sound" });
  const place = () => {
    if (player.hidden) player.before(dock);
    else player.append(dock);
  };
  place();
  observer = new MutationObserver(place);
  observer.observe(player, { attributes: true, attributeFilter: ["hidden"] });
  for (const event of ["playing", "pause", "ended", "error"]) archive.addEventListener(event, volumes);
}

export function stop(radio, slot = 0) {
  const id = key(radio, slot), t = tracks.get(id);
  if (!t) return;
  tracks.delete(id);
  if (solo === t) solo = null;
  t.socket?.close();
  t.node?.port.close();
  t.context.close();
  t.row.remove();
  if (!tracks.size) {
    observer.disconnect();
    for (const event of ["playing", "pause", "ended", "error"]) archive.removeEventListener(event, volumes);
    dock.remove();
    dock = null;
  }
  volumes();
}

export async function listenTo(radio, slot = 0) {
  const id = key(radio, slot);
  if (tracks.has(id)) return stop(radio, slot);
  mount();
  archive.pause();
  const context = new AudioContext({ latencyHint: "interactive" });
  const label = slot ? `${radio} VFO 2` : radio;
  const t = { label, context, gain: context.createGain(), pan: context.createStereoPanner(), muted: false };
  tracks.set(id, t);
  t.mute = button("Mute", () => { t.muted = !t.muted; volumes(); }, { cls: "small" });
  t.solo = button("Solo", () => { solo = solo === t ? null : t; volumes(); }, { cls: "small" });
  t.row = h("div", { class: "acts", role: "group", "aria-label": `Live ${label}` }, h("b", {}, `Live ${label}`),
    t.mute, t.solo, h("input", { type: "range", min: -1, max: 1, step: 0.05, value: 0, "aria-label": `Pan ${label}`,
      on: { input: ({ target }) => t.pan.pan.setTargetAtTime(Number(target.value), context.currentTime, 0.01) } }),
    button(`Stop ${label} audio`, () => stop(radio, slot), { cls: "small" }));
  dock.append(t.row);
  volumes();
  const lost = () => {
    if (tracks.get(id) !== t) return;
    stop(radio, slot);
    toast(`Live sound ended: ${label}.`);
  };
  try {
    await context.resume();
    await context.audioWorklet.addModule(new URL("./live-pcm.js", import.meta.url));
    if (tracks.get(id) !== t) return;
    t.node = new AudioWorkletNode(context, "live-pcm", { numberOfInputs: 0, outputChannelCount: [1] });
    t.node.connect(t.gain).connect(t.pan).connect(context.destination);
    t.node.onprocessorerror = lost;
    t.node.port.onmessage = ({ data }) => {
      t.row.dataset.rendered = data.frame;
      t.row.dataset.peak = data.peak.toFixed(2);
      t.row.dataset.gain = t.gain.gain.value.toFixed(2);
      if (!t.playing) { t.playing = true; notify(); }
    };
    t.socket = socketFor(`/live/radios/${encodeURIComponent(radio)}/audio`);
    t.socket.onmessage = ({ data }) => {
      if (new DataView(data).getUint8(0) === slot) t.node.port.postMessage(data, [data]);
    };
    t.socket.onclose = lost;
  } catch { lost(); }
}
