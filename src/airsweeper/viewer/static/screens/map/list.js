import { h } from "../../core/dom.js";
import { count, mhz } from "../../core/format.js";
import { roleHeading } from "../../core/names.js";
import { check } from "../../core/parts.js";
import { table } from "../../core/rows.js";
import { full } from "../../core/time.js";
import { downloads } from "./layers.js";

const measurement = (n, unit) => n == null ? "unknown" : `${n} ${unit}`;

/** Select only reports on this List page. Exports never widen the selection. */
export function reportList(points, { sort = "-t", signal }, { stationName, senderLink, motion }) {
  const columns = [
    ["t", "Time", (p) => full(p.t)],
    ["report", "Report"],
    ["station", roleHeading("sender"), (p) => p.station ? senderLink(p.station) : stationName(null)],
    ["latitude", "Latitude", (p) => p.latitude.toFixed(6), true],
    ["longitude", "Longitude", (p) => p.longitude.toFixed(6), true],
    ["altitude_m", "Height", (p) => measurement(p.altitude_m, "m"), true],
    ["speed_kmh", "Speed", (p) => measurement(p.speed_kmh, "km/h"), true],
    ["course_deg", "Course", (p) => measurement(p.course_deg, "°"), true],
    ...motion.filter(([key]) => points.some((p) => Number.isFinite(p[key])))
      .map(([key, label, unit]) => [key, label, (p) => measurement(p[key], unit), true]),
    ["freq_hz", "Frequency", (p) => Number.isFinite(p.freq_hz) ? mhz(p.freq_hz) : "Not reported", true],
    ["snr_db", "SNR", (p) => Number.isFinite(p.snr_db) ? `${p.snr_db} dB` : "Not reported", true],
    ["receiver", "Receiver", (p) => p.receiver || "Not reported"],
  ];
  const field = sort.replace(/^-/, "");
  const order = sort.startsWith("-") ? -1 : 1;
  const value = (p) => field === "station" ? (p.station ? stationName(p.station) : null) : p[field];
  const rows = columns.some(([name]) => name === field) ? points.toSorted((a, b) => {
    const left = value(a), right = value(b);
    if (left === right || (left == null && right == null)) return 0;
    if (left == null || right == null) return left == null ? 1 : -1;
    return order * (typeof left === "string" ? left.localeCompare(right) : left - right);
  }) : points;
  const files = downloads(signal, { formats: ["CSV", "GeoJSON"], label: "Download selected reports:" });
  const boxes = new Map();
  const selectAll = check("Select all shown reports", { on: { change: ({ target }) => {
    for (const box of boxes.values()) box.checked = target.checked;
    sync();
  } } });
  const all = selectAll.querySelector("input");
  const selected = h("small", { class: "quiet", role: "status" });
  function sync() {
    const shown = rows.filter((p) => boxes.get(p)?.checked);
    all.checked = shown.length > 0 && shown.length === rows.length;
    all.indeterminate = shown.length > 0 && shown.length < rows.length;
    selected.textContent = `${count(shown.length)} selected`;
    files.update(shown);
  }
  const fields = columns.map(([name, label, cell, num]) => ({ name, label, cell: (p) => cell ? cell(p) : p[name], num }));
  fields.push({ label: "Select", cell(p) {
    const box = h("input", { type: "checkbox", "aria-label": `Select report: ${full(p.t)}, ${stationName(p.station)}`,
      "data-name": "select", on: { change: sync } });
    boxes.set(p, box);
    return box;
  } });
  const grid = table({ label: "Position reports", columns: fields, rows, item: (p) => ({ key: p.key, rec: p.recording }) });
  sync();
  return h("div", {}, h("div", { class: "map-controls" }, selectAll, selected), files.controls, grid);
}
