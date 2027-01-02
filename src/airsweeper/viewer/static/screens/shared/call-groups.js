// Calls can group the cards they have loaded without changing the query or its cursor.
import { h } from "../../core/dom.js";
import { redraw } from "../../core/focus.js";
import { count } from "../../core/format.js";

export const CALL_GROUPS = [["", "None"], ["talkgroup", "Talkgroup"], ["channel", "Channel"]];

const keyOf = (row, group) => group === "talkgroup"
  ? row.dataset.groupTalkgroupId || "__none"
  : row.dataset.groupChannel || "__none";
const labelOf = (row, group) => group === "talkgroup"
  ? row.dataset.groupTalkgroupLabel || "No talkgroup"
  : row.dataset.groupChannelLabel || "Channel not recorded";

export function groupedCalls(signal) {
  let group = "";
  let node;
  let order = [];
  let observer;

  function prune() {
    if (!node) return;
    order = order.filter((row) => node.contains(row));
  }

  function rowsNow() {
    if (!node) return [];
    prune();
    const current = [...node.querySelectorAll("li.row.conv")];
    for (const row of current) if (!order.includes(row)) order.push(row);
    return order;
  }

  function rebuild() {
    if (!node) return;
    const rows = rowsNow();
    if (!group) {
      if (!node.querySelector(".call-group")) return;
      redraw(() => node.replaceChildren(...rows));
      return;
    }
    const grouped = new Map();
    for (const row of rows) {
      const key = keyOf(row, group);
      if (!grouped.has(key)) grouped.set(key, { label: labelOf(row, group), rows: [] });
      grouped.get(key).rows.push(row);
    }
    const made = [];
    for (const { label, rows: members } of grouped.values()) {
      made.push(h("li", { class: "call-group" }, h("h3", {}, `${label} · ${count(members.length)} loaded`)),
        ...members);
    }
    redraw(() => node.replaceChildren(...made));
  }

  function watch(target) {
    node = target.matches?.("ul.rows") ? target : target.querySelector("ul.rows");
    if (!node) return;
    const body = node;
    order = [...body.querySelectorAll("li.row.conv")];
    observer = new MutationObserver((changes) => {
      const added = changes.flatMap((change) => Array.from(change.addedNodes))
        .filter((child) => child.nodeType === 1 && child.matches?.("li.row.conv"));
      for (const row of added) if (!order.includes(row)) order.push(row);
      prune();
      if (!added.length || !group) return;
      observer.disconnect();
      rebuild();
      observer.observe(body, { childList: true });
    });
    observer.observe(body, { childList: true });
    signal.addEventListener("abort", () => observer.disconnect(), { once: true });
  }

  return {
    set(value) {
      group = value;
      if (observer) observer.disconnect();
      rebuild();
      if (observer && node) observer.observe(node, { childList: true });
    },
    watch,
    // Tests read the retained order to prove refreshes prune detached rows.
    get order() { return order.slice(); },
  };
}
