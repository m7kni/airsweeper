// Search can group the rows it has loaded without changing the query or the shared list's cursor.
import { h } from "../../core/dom.js";
import { redraw } from "../../core/focus.js";
import { count, mhz } from "../../core/format.js";
import { full } from "../../core/time.js";

export const GROUPS = [["", "None"], ["frequency", "Frequency"], ["protocol", "Protocol"]];

export function groupedBy(group, signal) {
  const parts = new WeakMap();
  const columns = [
    { label: "Item", cell(row) {
      const first = h("span", { "data-group-item": "" }, row.text || row.title);
      parts.set(first, group === "frequency"
        ? [row.freq_hz, row.freq_hz == null ? "Frequency not recorded" : mhz(row.freq_hz)]
        : [row.type, row.title || row.type || "Protocol not recorded"]);
      return first;
    } },
    { label: "Frequency", cls: "num", cell: (row) => row.freq_hz == null ? "Not recorded" : mhz(row.freq_hz) },
    { label: "Protocol", cell: (row) => row.title || row.type },
    { label: "Time", cell: (row) => full(row.t) },
  ];

  function watch(node) {
    const body = node.querySelector("tbody");
    const groups = new Map();
    const observer = new MutationObserver((changes) => {
      // The shared list replaces the entire body on a fresh reply, appends on pagination,
      // and owns the row elements. Move them, never recreate them or their selection controls.
      if (changes.some((change) => change.removedNodes.length)) groups.clear();
      const added = changes.flatMap((change) => Array.from(change.addedNodes))
        .filter((row) => row.parentNode === body && (row.dataset?.key || row.dataset?.burstGroup));
      observer.disconnect();
      redraw(() => {
        for (const row of added) {
          const [key, label] = parts.get(row.querySelector("[data-group-item]"));
          if (!groups.has(key)) {
            const heading = h("h3");
            const start = h("tr", { class: "search-group" }, h("th", { colspan: columns.length + 1 }, heading));
            body.insertBefore(start, row);
            groups.set(key, { heading, last: start, label, size: 0 });
          }
          const section = groups.get(key);
          if (section.last.nextSibling !== row) section.last.after(row);
          section.last = row;
          section.size += Number(row.dataset?.burstCount) || 1;
        }
        for (const { heading, label, size } of groups.values()) heading.textContent = `${label} · ${count(size)} loaded`;
      });
      observer.observe(body, { childList: true });
    });
    observer.observe(body, { childList: true });
    signal.addEventListener("abort", () => observer.disconnect(), { once: true });
  }

  return { grid: { label: "Grouped search results", columns }, watch };
}
