// What is stored of the item: each part with its own state, and the bytes themselves.
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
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

function download(hex, name) {
  const url = URL.createObjectURL(new Blob([Uint8Array.from(hex.match(/../g), (pair) => parseInt(pair, 16))]));
  h("a", { href: url, download: name }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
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
      button("Download bytes", () => download(raw, `${key.slice(0, 12)}.bin`), { cls: "small", icon: "down" })), says];
}

export default {
  title: "Stored data",
  fold: true,
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found) return null;
    const path = `/items/${encodeURIComponent(found.key)}`;
    const stored = await ctx.load(`${path}/media`, { recording: found.recording });
    // The player is a part of its own. Until it is there, the browser can open the sound itself.
    const listen = !found.encrypted && stored.audio.state === "available"
      && [" ", anchor("Open the audio", `api/v1${path}/audio?recording=${found.recording}`, { cls: "" })];
    return h("div", {},
      h("dl", {}, PARTS.map(([name, label]) => state(label, stored[name], name === "audio" && listen))),
      found.raw && dump(found));
  },
};
