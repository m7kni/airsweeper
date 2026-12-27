// What the sections of the panel share: the one reply about the item, and how to write its parts.
// api/items.py says what a part may have.
import { change, link } from "../../core/address.js";
import { h, styles } from "../../core/dom.js";
import { hz, mhz, seconds } from "../../core/format.js";
import { button } from "../../core/parts.js";
import { address, go } from "../../core/router.js";
import { full } from "../../core/time.js";

const LONG = 20; // a version can be a digest of 64 digits

/** Where the service has a part of the item, such as its conversation. */
export const path = ({ key }, ...end) => ["/items", encodeURIComponent(key), ...end].join("/");

/** Everything about the item. null when its key is in two recordings, and summary.js then asks which. */
export async function about(item, ctx) {
  styles("panel/item.css");
  const found = await ctx.load(path(item), { recording: item.rec });
  return found.several ? null : found;
}

/** Search for items with this value too. On the search screen it is added to what is there. */
function add(find) {
  const at = address();
  const before = at.screen === "search" ? at.filters.q?.join(" ") || "" : "";
  const q = ` ${before} `.includes(` ${find} `) ? before : `${before} ${find}`.trim();
  go(at.screen === "search" ? link("search", change(at, { filters: { q } })) : link("search", { filters: { q }, item: at.item }));
}

/** A long value is cut, and shown in full on demand. */
function short(text) {
  if (text.length <= LONG || /\s/.test(text)) return text;
  const box = h("span", { class: "short" }, h("code", {}, `${text.slice(0, 12)}…`), " ");
  const all = h("code", { tabindex: "-1" }, text);
  const open = () => {
    box.replaceChildren(all);
    all.focus({ preventScroll: true }); // the button that had it is gone
  };
  box.append(button("Show all", open, { cls: "link" }));
  return box;
}

const WRITE = {
  __proto__: null, // the name comes from the server
  time: (v) => full(v),
  length: (v) => seconds(v),
  seconds: (v) => seconds(v),
  mhz,
  hz,
  db: (v) => `${v} dB`,
  dbfs: (v) => `${v} dBFS`,
};

export function words({ value, says, unit, as }) {
  if (says) return says.toLowerCase().startsWith(String(value)) ? says : `${says} (${value})`;
  if (WRITE[as]) return WRITE[as](value);
  if (typeof value === "boolean") return value ? "yes" : "no";
  return unit ? `${value} ${unit}` : String(value);
}

/** The value of a part. Choosing one that the search can find adds it as a filter. */
export function show(part) {
  if (part.hidden) return h("span", { class: "quiet" }, part.hidden);
  if (part.as === "length" && part.value === null) {
    return h("span", { class: "length" }, h("i", { class: "start", "aria-hidden": "true" }), "length unknown");
  }
  const text = words(part);
  const exact = String(part.value) === text ? undefined : String(part.value);
  const cut = short(text);
  if (!part.find || cut !== text) {
    const find = part.find && button("Find", () => add(part.find), { cls: "link", aria: `Find items with ${part.label} ${text}` });
    return h("span", { "data-tip": exact }, cut, find && [" ", find]);
  }
  return button(text, () => add(part.find), {
    cls: "link value", name: `find ${part.find}`, aria: `Find items with ${part.label} ${text}`,
    tip: exact ? `Add as a filter. Exactly ${exact}` : "Add as a filter",
  });
}

export const line = (label, ...value) => h("div", {}, h("dt", {}, label), h("dd", {}, value));

/** Parts as names and values. A part with others inside it opens as a tree. */
export function lines(parts) {
  const made = [];
  let list;
  for (const part of parts) {
    if (part.parts) {
      list = null;
      made.push(h("details", { class: "tree" },
        h("summary", {}, part.label, h("small", { class: "quiet" }, ` ${part.parts.length}`)), lines(part.parts)));
      continue;
    }
    if (!list) made.push((list = h("dl")));
    list.append(line(part.label, show(part)));
  }
  return made;
}
