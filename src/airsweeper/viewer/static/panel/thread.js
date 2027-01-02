// The chronological text thread around a message: prior and later messages for the same
// recipient, channel, talkgroup or party pair. The service keeps withheld payloads redacted.
import { h } from "../core/dom.js";
import { badge, button } from "../core/parts.js";
import { openItem } from "../core/router.js";
import { date, full, time } from "../core/time.js";
import { about, path } from "./shared/item.js";

const META = {
  __proto__: null,
  type: "Type", function: "Function", speed: "Speed (baud)", address: "Address",
  hop_limit: "Hop limit", channel: "Channel", blocks: "Blocks", blocks_received: "Blocks received",
  payload_state: "Payload", destination: "To", source: "From", pdu_type: "PDU", service: "Service",
  zone: "Zone", paging_area: "Paging area", port: "Port", path: "Path", slot: "Slot",
  udt_format: "Format", packet_format: "Format", certainty: "Certainty",
  corrected_bits: "Corrected bits", network_version: "Network version", frame: "Frame",
  services: "Services", country_code: "Country", operator_code: "Operator", subsequence: "Subsequence",
};
const called = (who) => (who.name ? `${who.name} (${who.value})` : who.value);
const chips = (people) => [...new Map(people.map((who) => [who.id, who])).values()]
  .map((who) => h("span", { class: "tag", "data-tip": who.role }, called(who)));

function metaText(meta) {
  return Object.entries(meta || {}).map(([name, value]) => {
    const label = META[name] || name.replaceAll("_", " ");
    const text = Array.isArray(value) ? value.join(" → ") : String(value);
    return `${label}: ${text}`;
  }).join(" · ");
}

export default {
  title: "Thread",
  async render(item, ctx) {
    // Only existing message or frame items with text (or a withheld payload) have a thread.
    const detail = await about(item, ctx).catch(() => null);
    if (!detail || ctx.signal.aborted) return null;
    const hasText = (detail.texts || []).some((one) => one.text || one.hidden);
    if (!["message", "frame"].includes(detail.kind) || !(detail.encrypted || hasText)) return null;
    const target = detail.key && detail.recording ? { key: detail.key, rec: detail.recording } : item;
    const found = await ctx.load(path(target, "thread"), { recording: target.rec });
    if (found.several || !found.thread || !found.items.length) return null;
    const minutes = Math.round(found.thread.window_seconds / 60);
    const span = minutes >= 120 ? `${Math.round(minutes / 60)} hours` : `${minutes} minutes`;
    const list = h("ol", { class: "thread-list", "aria-label": "Message thread" });
    for (const one of found.items) {
      const meta = metaText(one.meta);
      const text = one.text
        ? h("p", { class: "thread-text" }, one.text)
        : h("p", { class: "thread-text quiet" },
          one.encrypted || one.text_state === "hidden" ? "Text not shown" : one.payload_state === "incomplete" ? "No text assembled" : "No text");
      list.append(h("li", { class: `thread-item${one.current ? " current" : ""}`, "data-key": one.key },
        h("div", { class: "thread-meta" },
          h("time", { datetime: one.t, "data-tip": full(one.t) }, `${date(one.t)} ${time(one.t)}`),
          h("span", { class: "quiet small" }, one.title),
          one.encrypted && badge("Encrypted", { icon: "lock" }),
          one.current && badge("This message"),
          !one.current && button("Open", () => openItem({ key: one.key, rec: one.recording }), {
            cls: "link small", aria: `Open message at ${full(one.t)}`,
          })),
        one.identities.length > 0 && h("div", { class: "thread-people" }, chips(one.identities)),
        text,
        meta && h("p", { class: "thread-meta quiet small" }, meta)));
    }
    return h("div", { class: "thread-view" },
      h("p", { class: "quiet small" },
        `${found.items.length} ${found.items.length === 1 ? "message" : "messages"} in this thread, up to ${span} either side.`),
      list);
  },
};
