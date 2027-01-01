// Derived values come from consecutive individual readings, never from bucket extremes.
import { h, svg } from "../../core/dom.js";
import { button, check, field } from "../../core/parts.js";
import { full } from "../../core/time.js";

const HOUR = 3600e3;
export const GAP = 6 * HOUR;

function derive(one, mode) {
  const points = [];
  let gap = true;
  for (let i = 1; i < one.points.length; i++) {
    const next = one.points[i], prior = one.points[i - 1];
    const elapsed = Date.parse(next.t) - Date.parse(prior.t);
    const delta = next.value - prior.value;
    if (next.break_before || elapsed <= 0 || elapsed > GAP || delta < 0) {
      gap = true;
      continue;
    }
    points.push({ ...next, break_before: gap, value: mode === "rate" ? delta * HOUR / elapsed : delta });
    gap = false;
  }
  return { ...one, points, unit: mode === "rate" ? `${one.unit || "units"}/h` : one.unit };
}

function download(data) {
  const rows = [["name", "unit", "time_utc", "until_utc", "minimum", "maximum", "samples"]];
  for (const { name, unit, points, buckets } of data) {
    for (const p of buckets || points) {
      rows.push([name, unit, p.t, p.until, p.min ?? p.value, p.max ?? p.value, p.samples ?? 1]);
    }
  }
  downloadRows(rows, "readings.csv");
}

function downloadRows(rows, download) {
  const cell = (value) => {
    if (typeof value === "number") return value;
    const text = String(value ?? "");
    const safe = /^[\t\r\n]/.test(text) || /^[=+\-@'|%＝＋－＠]/u.test(text.trimStart()) ? `'${text}` : text;
    return `"${safe.replaceAll('"', '""')}"`;
  };
  const text = rows.map((row) => row.map(cell).join(",")).join("\r\n");
  const href = URL.createObjectURL(new Blob([text], { type: "text/csv;charset=utf-8" }));
  h("a", { href, download }).click();
  setTimeout(() => URL.revokeObjectURL(href), 30000);
}

/** Export only readings already disclosed on the filtered device page. */
export function downloadDevices(devices) {
  const rows = [["device_id", "device_name", "frequency_hz", "name", "unit", "time_utc", "value", "reading"]];
  for (const { device, freq_hz, metrics } of devices) {
    const columns = [device.id, device.name, freq_hz];
    if (!metrics?.length) rows.push([...columns, null, null, null, null, "no readable value"]);
    for (const metric of metrics || []) {
      const series = [...columns, metric.name, metric.unit];
      rows.push([...series, metric.t, metric.value, "latest"]);
      for (const point of metric.points) {
        if (point.t !== metric.t || point.value !== metric.value) rows.push([...series, point.t, point.value, "recent"]);
      }
    }
  }
  downloadRows(rows, "device-readings.csv");
}

function overlay(data, sharedScale) {
  const times = data.flatMap((one) => one.points.map((p) => Date.parse(p.t)));
  const first = Math.min(...times), last = Math.max(...times);
  const marks = [];
  const shared = sharedScale && data.flatMap(({ points }) => points.map((p) => p.value));
  const keys = data.map(({ name, unit, points }, i) => {
    const values = points.map((p) => p.value);
    const low = Math.min(...values), high = Math.max(...values);
    const floor = shared ? Math.min(...shared) : low, ceil = shared ? Math.max(...shared) : high;
    const colour = `hsl(${(i * 137 + 205) % 360} 65% 48%)`;
    const starts = points.map((p, j) => !j || p.break_before || Date.parse(p.t) - Date.parse(points[j - 1].t) > GAP);
    const path = points.map((p, j) => {
      const x = last === first ? 500 : (Date.parse(p.t) - first) * 1000 / (last - first);
      const y = ceil === floor ? 100 : 195 - (p.value - floor) * 190 / (ceil - floor);
      const isolated = starts[j] && (starts[j + 1] || j === points.length - 1);
      return `${starts[j] ? "M" : "L"}${x} ${y}${isolated ? "h0" : ""}`;
    }).join("");
    marks.push(svg("path", { d: path, fill: "none", stroke: colour, "stroke-width": 4, "stroke-linecap": "round" }));
    return h("li", {}, h("span", { style: { color: colour }, "aria-hidden": "true" }, "■ "),
      `${name}: ${low} to ${high}${unit ? ` ${unit}` : ""}`);
  });
  return h("figure", { class: "device-series", "aria-label": sharedScale ? "Device overlay" : "Series overlay" },
    h("figcaption", {}, sharedScale ? "Device overlay. All devices share one value scale." :
      "Series overlay. Each series uses its own value scale. See the individual tables below."),
    h("ul", { class: "acts", style: { "list-style": "none" } }, keys),
    svg("svg", { viewBox: "-4 0 1008 200", style: { width: "100%" }, "aria-hidden": "true" }, marks),
    h("p", { class: "quiet" }, `${full(first)} to ${full(last)}`));
}

/** Compare cards that have the same reading and unit, without loading more history. */
export function compareDevices(devices, who, label) {
  const groups = new Map();
  for (const { device, metrics } of devices) {
    for (const metric of metrics || []) {
      if (!metric.unit || !metric.points.length) continue;
      const key = JSON.stringify([metric.name, metric.unit]);
      if (!groups.has(key)) groups.set(key, { label: `${label(metric.name, metric.unit)} (${metric.unit})`, series: [] });
      groups.get(key).series.push({ ...metric, name: who(device) });
    }
  }
  const choices = [...groups].filter(([, { series }]) => series.length > 1);
  if (!choices.length) return null;
  const plot = h("div");
  function draw(key) {
    const { series } = groups.get(key);
    plot.replaceChildren(overlay(series.slice(0, 8), true));
    if (series.length > 8) plot.append(h("p", { class: "quiet" }, "Showing the first eight matching devices on this page."));
  }
  const picker = field("Compare reading", { name: "compare-reading", value: choices[0][0],
    options: choices.map(([key, { label }]) => [key, label]), on: { change: ({ target }) => draw(target.value) } });
  draw(choices[0][0]);
  return h("details", { class: "card" }, h("summary", {}, "Compare device trends"), picker, plot);
}

/** Draw the selected view, retaining raw range buckets for zoom but not derived exports. */
export function charts(data, meters, draw) {
  const plots = h("div");
  const mode = h("select", { on: { change: refresh } },
    [["raw", "Raw"], ["delta", "Delta"], ["rate", "Rate per hour"]].map(([value, label]) => h("option", { value }, label)));
  const compare = check("Overlay series", { on: { change: refresh } });
  const overlayInput = compare.querySelector("input");
  let shown;
  const exportButton = button("Download series CSV", () => download(shown), { cls: "small" });
  function refresh() {
    const raw = mode.value === "raw";
    const series = data.map((one) => raw || one.buckets ? one : derive(one, mode.value));
    shown = series.filter((one) => raw || !one.buckets);
    const lines = shown.filter((one) => one.points.length);
    exportButton.disabled = !shown.some((one) => one.buckets || one.points.length);
    plots.replaceChildren(...[
      !raw && h("p", { class: "quiet" }, "Use this for cumulative readings only. Resets, duplicate times and gaps are left out."),
      !raw && series.some((one) => one.buckets) && h("p", { class: "quiet" }, "Ranges remain raw and are not in this export. Zoom in to compare individual readings."),
      overlayInput.checked && (lines.length > 1 ? overlay(lines) : h("p", { class: "quiet" }, "Choose a range with individual readings in two series to compare them.")),
      ...series.map(draw),
    ].filter(Boolean));
  }
  refresh();
  return h("div", {}, h("div", { class: "acts" }, meters && h("label", {}, "Cumulative meter ", mode),
    data.length > 1 && compare, exportButton), plots);
}
