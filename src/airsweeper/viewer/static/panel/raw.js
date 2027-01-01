// What is stored of the item: each part with its own state, and the bytes themselves.
import { get } from "../core/api.js";
import { clipSound } from "../core/clip-sound.js";
import { h } from "../core/dom.js";
import { count, hz, seconds } from "../core/format.js";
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

function select(node) {
  const range = document.createRange();
  range.selectNodeContents(node);
  const chosen = getSelection();
  chosen.removeAllRanges();
  chosen.addRange(range);
}

/** Copy without the clipboard API, which a browser has only over https or on this machine. */
function copyByCommand(text) {
  let filled = false;
  const fill = (event) => {
    event.clipboardData.setData("text/plain", text);
    event.preventDefault();
    filled = true;
  };
  document.addEventListener("copy", fill, { once: true });
  try {
    return document.execCommand("copy") && filled;
  } finally {
    document.removeEventListener("copy", fill);
  }
}

async function copy(text, shown) {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Refused. The older way may still be allowed.
  }
  select(shown); // the command needs a selection, and it stays for the owner if that fails too
  return copyByCommand(text);
}

function save(content, name) {
  const url = URL.createObjectURL(new Blob([content]));
  h("a", { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

const unhex = (hex) => Uint8Array.from(hex.match(/../g), (pair) => parseInt(pair, 16));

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

function dump({ raw, key }) {
  const text = raw.match(/.{1,32}/g).map((row) => row.match(/../g).join(" ")).join("\n");
  const shown = h("pre", { tabindex: "0", "aria-label": "Raw bytes" }, text);
  const says = h("p", { role: "status", class: "small" });
  const run = async () => {
    says.textContent = "";
    says.textContent = (await copy(raw, shown)) ? "Copied."
      : "Not copied, because the browser does not allow it. The bytes are selected: press Ctrl+C or Cmd+C, or download them.";
  };
  return [h("h3", {}, "Raw bytes"), shown,
    h("div", { class: "acts" }, button("Copy bytes", run, { cls: "small" }),
      button("Download bytes", () => save(unhex(raw), `${key.slice(0, 12)}.bin`), { cls: "small", icon: "down" })), says];
}

export default {
  title: "Stored data",
  fold: true,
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
      h("dl", {}, PARTS.map(([name, label]) => state(label, stored[name], beside[name]))),
      found.raw && dump(found));
  },
};
