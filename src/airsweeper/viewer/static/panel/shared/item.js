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

const baud = ({ name, value, unit }) => name === "symbol_rate" && Number.isFinite(value) && (!unit || unit === "a second" || unit === "Bd");

export function words(part) {
  const { value, says, unit, as } = part;
  if (says) return value === null || says.toLowerCase().startsWith(String(value)) ? says : `${says} (${value})`;
  if (WRITE[as]) return WRITE[as](value);
  if (baud(part)) return `${value} Bd`;
  if (typeof value === "boolean") return value ? "yes" : "no";
  return unit ? `${value} ${unit}` : String(value);
}

function rounded(part) {
  const { value, as } = part;
  if (as === "db" || as === "dbfs") return words({ ...part, value: Number(value.toFixed(1)) });
  if (baud(part)) return words({ ...part, value: Math.round(value) });
}

/** The value of a part. Choosing one that the search can find adds it as a filter. */
export function show(part, brief) {
  if (part.hidden) return h("span", { class: "quiet" }, part.hidden);
  if (part.as === "length" && part.value === null) {
    return h("span", { class: "length" }, h("i", { class: "start", "aria-hidden": "true" }), "length unknown");
  }
  const text = brief ?? words(part);
  const exact = part.name === "status" || String(part.value) === text ? undefined : String(part.value);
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

const CALL_FIELDS = {
  ctcss_hz: { label: "CTCSS tone" },
  dcs_code: { label: "DCS code" },
  audio_peak_dbfs: { label: "Audio peak", as: "dbfs" },
  privacy_evidence: { label: "DMR privacy evidence" },
};

/** Move matching item parts into the summary, retaining their values and search actions. */
export function callParts({ kind, call_metadata: metadata, fields, readings }) {
  if (kind !== "call" || !metadata) return { facts: [], fields, readings };
  const parts = [...fields, ...readings];
  const moved = new Set();
  const facts = [];
  for (const [name, format] of Object.entries(CALL_FIELDS)) {
    if (!Object.hasOwn(metadata, name)) continue;
    const part = parts.find((one) => one.name === name && one.value === metadata[name] && !one.hidden);
    if (!part) continue;
    moved.add(part);
    facts.push({ ...part, ...format, label: part.label.includes(" of ") ? part.label : format.label });
  }
  return { facts, fields: fields.filter((one) => !moved.has(one)), readings: readings.filter((one) => !moved.has(one)) };
}

/** Describe only observations present in the reply, never infer them from current availability. */
export function callObservationParts(seen) {
  if (!seen) return [];
  const parts = [];
  if (seen.observed_available != null) parts.push({
    name: "observed_available", label: "Audio observation",
    value: seen.observed_available ? "Audio available when observed" : "Audio unavailable when observed",
  });
  if (seen.observed_encrypted != null) parts.push({
    name: "observed_encrypted", label: "Encryption observed", value: seen.observed_encrypted ? "Yes" : "No",
  });
  if (seen.restricted) parts.push({ name: "restricted", label: "Restriction", value: "Restricted" });
  if (seen.historical_reason === "accepted_without_observations") parts.push({
    name: "historical_reason", label: "Observation history", value: "Imported without call observations",
  });
  return parts;
}

/** Keep the exact values behind a disclosure and in the original search filters. */
export function lines(parts, explain, exact = []) {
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
    const brief = !part.hidden ? explain?.(part) ?? rounded(part) : undefined;
    if (brief && brief !== words(part)) exact.push(h("li", {}, part.label, " ", h("code", {}, words(part))));
    list.append(line(part.label, show(part, brief)));
  }
  if (exact.length) made.push(h("details", {}, h("summary", {}, "Technical detail"), h("ul", {}, exact)));
  return made;
}
