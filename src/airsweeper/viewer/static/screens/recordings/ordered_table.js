// These tables order only the rows supplied by their screen, not the server's cursor.
import { h } from "../../core/dom.js";
import { button } from "../../core/parts.js";
import { tableRow } from "../../core/rows.js";

function compare(a, b, direction) {
  // Missing values stay at the end in both directions.
  if (a == null || b == null) return Number(a == null) - Number(b == null);
  return direction * (typeof a === "number" ? a - b : String(a).localeCompare(String(b), "en-GB"));
}

export function orderedTable(label, initialColumns) {
  const columns = [];
  const entries = [];
  const headings = h("tr");
  const body = h("tbody");
  let sorting, selectedHeader, selectedMark, direction, accepts = () => true, visible = [];
  const draw = () => {
    visible = entries.filter(({ row }) => accepts(row));
    if (sorting) {
      const { order } = sorting;
      visible.sort((a, b) => compare(order(a.row), order(b.row), direction));
    }
    body.replaceChildren(...visible.map(({ node }) => node));
  };
  function column(spec) {
    const header = h("th", { scope: "col" });
    if (spec.order) {
      const directionMark = h("span", { "aria-hidden": "true" });
      header.append(button(spec.label, () => {
        if (sorting === spec) direction *= -1;
        else {
          selectedHeader?.removeAttribute("aria-sort");
          if (selectedMark) selectedMark.textContent = "";
          sorting = spec;
          selectedHeader = header;
          selectedMark = directionMark;
          direction = 1;
        }
        header.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
        directionMark.textContent = direction === 1 ? " ↑" : " ↓";
        draw();
      }, { cls: "link" }), directionMark);
    } else if (spec.label) header.textContent = spec.label;
    headings.append(header);
    columns.push(spec);
    for (const { row, node } of entries) node.append(tableRow(row, [spec]).firstElementChild);
  }
  initialColumns.forEach(column);
  return {
    node: h("div", { class: "scroll card flush" }, h("table", { class: "wide", "aria-label": label }, h("thead", {}, headings), body)),
    column,
    get count() { return visible.length; },
    add(rows) {
      const fresh = new Set(rows.map((row) => ({ row, node: tableRow(row, columns) })));
      entries.push(...fresh);
      draw();
      return visible.find((one) => fresh.has(one))?.node;
    },
    filter(match) {
      accepts = match;
      draw();
    },
  };
}
