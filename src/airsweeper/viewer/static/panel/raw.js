// What is stored of the item: frame bytes first, then each part with its own state.
import { get } from "../core/api.js";
import { bitBench } from "../core/bit-bench.js";
import { clipSound } from "../core/clip-sound.js";
import { h } from "../core/dom.js";
import { count, hz, seconds } from "../core/format.js";
import { hexInspector } from "../core/hex-inspector.js";
import { anchor, badge, button } from "../core/parts.js";
import { about } from "./shared/item.js";

const STATES = {
  __proto__: null, // the state comes from the server
  available: ["Available", "check", "good"],
  never: ["Never captured", "x"],
  left_out: ["Left out by policy", "lock"],
  waiting: ["Waiting", "clock"],
  missing: ["Missing", "warn", "bad"],
  offline: ["Storage offline", "gap"],
  not_available: ["Not available yet", "gap"],
  not_kept: ["Not kept", "x"],
  removed: ["Removed", "x"],
  damaged: ["Cannot be used", "warn", "bad"],
  unknown: ["Not known now", "clock"],
};
const PARTS = [
  ["audio", "Audio"], ["bytes", "Raw bytes"], ["samples", "Raw samples"], ["spectrum", "Stored spectrum"], ["pictures", "Pictures"],
];

/** One line of the list, such as "Audio: Missing" with the reason. */
export function state(label, { state: name, message, bytes }, ...more) {
  const [text, icon, tone] = STATES[name] || [name, "q"];
  return h("div", {}, h("dt", {}, label), h("dd", {}, badge(text, { icon, tone }),
    bytes !== undefined && h("span", { class: "quiet small" }, ` ${count(bytes)} bytes`), more,
    message && h("small", { class: "quiet why" }, message)));
}

function save(content, name) {
  const url = URL.createObjectURL(new Blob([content]));
  h("a", { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

/** One clip with its two SigMF files. The server checks it first, so that a fault is told here. */
function clip(one, path, { signal }) {
  const says = h("p", { role: "status", class: "small" });
  const place = { recording: one.recording, clip: one.clip };
  const run = (then) => async ({ currentTarget: pressed }) => {
    pressed.disabled = true;
    says.textContent = "Checking the clip";
    try {
      then(await get(`${path}/clip.sigmf-meta`, place, signal));
      says.textContent = "The download has started. Keep both files of a clip together.";
    } catch (error) {
      if (!signal.aborted) says.textContent = `Not downloaded. ${error.message}`;
    } finally {
      pressed.disabled = false;
    }
  };
  const samples = () => h("a", { href: `api/v1${path}/clip.sigmf-data?${new URLSearchParams(place)}`, download: true }).click();
  const facts = [seconds(one.seconds), `${hz(one.usable_hz)} wide`, `${count(one.bytes)} bytes`,
    !one.whole && "holds only a part of the item", one.partly_silent && "other signals are silenced"].filter(Boolean);
  return h("div", { class: "clip" }, h("p", { class: "small" }, facts.join(", ")),
    clipSound(one, path, () => ({ params: place }), signal),
    h("div", { class: "acts" }, button("Download samples (SigMF)", run(samples), { cls: "small", icon: "down" }),
      button("Download metadata (SigMF)", run((meta) => save(JSON.stringify(meta), `airsweeper-${one.clip}.sigmf-meta`)), { cls: "small", icon: "down" })), says);
}

function clips([best, ...others], path, ctx) {
  const more = `${count(others.length)} more ${others.length === 1 ? "clip" : "clips"}`;
  return [clip(best, path, ctx),
    others.length > 0 && h("details", {}, h("summary", { class: "small" }, more), others.map((one) => clip(one, path, ctx)))];
}

// A short frame opens straight away; a long one has a one-click summary.
const CONCISE_BYTES = 256;

function frameBytes(found) {
  if (!found.raw) return h("p", { class: "quiet small" }, "No frame bytes are stored for this item.");
  const benchBox = h("div", { class: "hex-bench" });
  let bench = null;
  const openBench = (bits) => {
    if (!bench) {
      bench = bitBench();
      benchBox.append(bench.element);
    }
    bench.set(bits);
    benchBox.querySelector("textarea")?.focus?.({ preventScroll: true });
  };
  const inspector = hexInspector(found.raw, {
    spans: found.spans || [],
    name: (found.key || "frame").slice(0, 12),
    onOpenBitBench: openBench,
  });
  const block = h("div", { class: "frame-bytes" }, inspector, benchBox);
  const size = found.raw.length / 2;
  if (size > CONCISE_BYTES) {
    return h("details", { class: "tree frame-bytes-fold" },
      h("summary", {}, `Frame bytes (${count(size)} bytes)`), block);
  }
  return block;
}

export default {
  title: "Frame bytes",
  fold: false,
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return null;
    const path = `/items/${encodeURIComponent(found.key)}`;
    const stored = await ctx.load(`${path}/media`, { recording: found.recording });
    if (!ctx.signal.aborted) ctx.canMeasure(!found.encrypted && stored.samples.state === "available" && Boolean(stored.samples.clips?.length));
    // The player is a part of its own. Until it is there, the browser can open the sound itself.
    const listen = !found.encrypted && stored.audio.state === "available"
      && [" ", anchor("Open the audio", `api/v1${path}/audio?recording=${found.recording}`, { cls: "" })];
    const beside = { audio: listen, samples: stored.samples.clips && clips(stored.samples.clips, path, ctx) };
    return h("div", {},
      frameBytes(found),
      h("details", { class: "tree" },
        h("summary", {}, "Stored data"),
        h("dl", {}, PARTS.map(([name, label]) => state(label, stored[name], beside[name])))));
  },
};
