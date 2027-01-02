// Neighbouring frames that share a correlation or sequence field.
import { h } from "../core/dom.js";
import { badge, button } from "../core/parts.js";
import { openItem } from "../core/router.js";
import { full } from "../core/time.js";
import { about } from "./shared/item.js";

export default {
  title: "Related sequence",
  async render(item, ctx) {
    const found = await about(item, ctx);
    if (!found?.sequence) return null;
    const seq = found.sequence;
    const seen = new Set(seq.entries.map((entry) => entry.position).filter((pos) => pos !== null));
    const leading = seq.gaps.filter((gap) => gap.before !== null && !seen.has(gap.before));
    const gapBefore = new Map(
      seq.gaps.filter((gap) => gap.before !== null && seen.has(gap.before)).map((gap) => [gap.before, gap]),
    );
    const trailing = seq.gaps.filter((gap) => gap.before === null);
    const gapText = (gap) => `Missing ${seq.position_label.toLowerCase()} ${gap.missing.join(", ")}`;
    const gap = (one) => h("li", { class: "sequence-gap" }, badge(gapText(one), { icon: "warn", tone: "bad" }));
    const entries = leading.map(gap);
    for (const entry of seq.entries) {
      if (entry.position !== null && gapBefore.has(entry.position)) {
        entries.push(gap(gapBefore.get(entry.position)));
        gapBefore.delete(entry.position);
      }
      const parts = [
        entry.position !== null ? `${seq.position_label} ${entry.position}` : null,
        full(entry.t),
        Number.isFinite(entry.snr_db) ? `${Number(entry.snr_db.toFixed(1))} dB` : null,
      ].filter(Boolean);
      entries.push(h("li", { class: entry.current ? "sequence-item current" : "sequence-item", "data-key": entry.key },
        button(parts.join(" · "), () => openItem({ key: entry.key, rec: entry.recording }), { cls: "link value" }),
        entry.current && badge("This item")));
    }
    for (const one of trailing) entries.push(gap(one));
    return h("div", { class: "related-sequence" },
      h("p", { class: "quiet small" }, `${seq.label} ${seq.value} · ${seq.entries.length} frames within ${seq.window_seconds} s`),
      h("ol", { class: "plain sequence-list", "aria-label": "Related sequence" }, entries),
      seq.truncated && h("p", { class: "quiet small" }, "Only the nearest frames are listed."));
  },
};
