// Lists of items: the approved two-line row, and a table. Both open the item in the side panel,
// mark the open one and work with the shortcuts for next and previous.
import { change, link } from "./address.js";
import { h } from "./dom.js";
import { icon } from "./icons.js";
import { address, isOpen, openItem } from "./router.js";

/** Store the exact destination separately from what activation does to the control. */
export const detailTarget = ({ key, rec }) => ({ "data-open": key, "data-open-recording": rec });

/** Follow a result's detail address without activating its button or disclosure. */
export function openResult(control) {
  const { open: key, openRecording: rec } = control.dataset;
  openItem({ key, rec });
}

const opener = (item) => ({ type: "button", ...detailTarget(item), on: { click: ({ currentTarget }) => openResult(currentTarget) } });
const row = ({ key }, cls = "", keys = [key]) => ({ class: `${cls.trim()} ${keys.some(isOpen) ? "open" : ""}`.trim() || undefined, "data-key": key });

const bar = (strength) => {
  const text = `${strength} dB above the noise`;
  return [
    h("span", { class: "str", "data-tip": text, "aria-hidden": "true" },
      h("i", { style: { width: `${Math.max(0, Math.min(100, (strength / 45) * 100))}%` } })),
    h("span", { class: "sr" }, text), // Outside the bar, which is hidden on narrow screens.
  ];
};

/**
 * item: {key, rec}. icon: a name from icons.js. dashed: true for an unknown signal. sub: short texts
 * or elements. time and day: what to show at the end. strength: dB above the noise. before and
 * after: elements beside the row, such as a tick box and a Play button. more: elements under the rest.
 * keys: the row also stands for these items, so it is marked while one of them is open.
 */
export const itemRow = ({ item, icon: picture, dashed, title, sub = [], time, day, strength, before, after, more, cls = "", keys }) =>
  h("li", { ...row(item, `row ${cls}`, keys), "data-keys": keys?.join(" ") }, before,
    h("button", { class: "row-main", ...opener(item) },
      h("span", { class: dashed ? "fi dashed" : "fi" }, icon(picture)),
      h("span", { class: "row-text" }, h("span", { class: "row-title" }, title),
        h("span", { class: "row-sub" }, sub.map((part) => (typeof part === "string" ? h("span", {}, part) : part))), more),
      h("span", { class: "row-end" }, h("time", {}, time), h("small", {}, day), Number.isFinite(strength) && bar(strength))),
    after);

export const itemList = (rows) => h("ul", { class: "rows" }, rows);

/** A heading that sorts by name, and by "-name" when chosen again. */
function sorter({ label, name }) {
  const now = address();
  const state = now.sort === name ? "ascending" : now.sort === `-${name}` ? "descending" : undefined;
  const sort = state === "ascending" ? `-${name}` : name;
  return h("th", { scope: "col", "aria-sort": state },
    h("a", { href: link(now.screen, change(now, { sort })), "data-name": `sort ${name}` }, label),
    state && h("span", { "aria-hidden": "true" }, state === "ascending" ? " ↑" : " ↓"));
}

/** A row for a shared table, optionally with a button to open its item in the first cell. */
export function tableRow(r, columns, item) {
  return h("tr", item ? row(item) : {}, columns.map((column, i) => {
    const cls = [column.num && "num", column.cls].filter(Boolean).join(" ") || undefined;
    const value = column.cell(r);
    return h("td", { class: cls }, item && i === 0 ? h("button", { class: "btn link", ...opener(item) }, value) : value);
  }));
}

/**
 * columns: [{label, cell(row), name, num, cls}]. A column with a name can be sorted, and the address
 * then holds the sort. item(row) returns {key, rec} and makes the first cell open that item.
 */
export function table({ label, columns, rows, item }) {
  return h("div", { class: "scroll card flush" },
    h("table", { class: "wide", "aria-label": label },
      h("thead", {}, h("tr", {}, columns.map((c) => (c.name ? sorter(c) : h("th", { scope: "col" }, c.label))))),
      h("tbody", {}, rows.map((r) => tableRow(r, columns, item?.(r))))));
}
