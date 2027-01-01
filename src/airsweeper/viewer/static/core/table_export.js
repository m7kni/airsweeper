// Export a caller's filtered rows, in display order, without fetching more data.
import { h } from "./dom.js";
import { button } from "./parts.js";

function csvCell(value) {
  let text = value == null ? "" : typeof value === "object" ? JSON.stringify(value) : String(value);
  // Quoting alone does not stop spreadsheets evaluating formula cells. Keep
  // actual numbers numeric. Check text after characters spreadsheets may skip.
  if (typeof value === "string" && /^[\s\p{Cc}\p{Cf}]*[=+\-@＝＋－＠\t\r\n]/u.test(text)) {
    text = `'${text}`;
  }
  return `"${text.replaceAll('"', '""')}"`;
}

function csv(rows) {
  const keys = [...new Set(rows.flatMap(Object.keys))];
  const line = (cells) => cells.map(csvCell).join(",") + "\r\n";
  return line(keys) + rows.map((row) => line(keys.map((key) => Object.hasOwn(row, key) ? row[key] : null))).join("");
}

/** Download projected plain row objects in order. Supply csvText only for an existing CSV format. */
export function tableExport(filename, rows, {
  label = "Export rows on this page", scope = "Rows on this page", csvText = csv, csvLabel = "Export CSV",
} = {}) {
  if (!rows.length) return null;
  function save(ext, text, type) {
    const href = URL.createObjectURL(new Blob([text], { type }));
    h("a", { href, download: `${filename}.${ext}` }).click();
    setTimeout(() => URL.revokeObjectURL(href), 10000);
  }
  return h("div", { class: "acts", role: "group", "aria-label": label },
    button(csvLabel, () => save("csv", csvText(rows), "text/csv;charset=utf-8"), { cls: "small" }),
    button("Export JSON", () => save("json", JSON.stringify(rows, null, 2) + "\n", "application/json"), { cls: "small" }),
    h("span", { class: "small quiet" }, scope));
}
