// Only use the values which were authorised for this picture, never the rendered colours.
import { h, svg } from "./dom.js";
import { full, zone } from "./time.js";
import { WIDTH, HEIGHT, axes, colours } from "./waterfall.js";

function cell(tile, hz, second) {
  const a = tile.about;
  const x = Math.round((hz - a.low_hz) / a.bin_hz);
  const y = Math.round((second - a.first_row_second) / a.row_seconds);
  if (x >= 0 && x < a.columns && y >= 0 && y < a.rows) {
    return a.level_low + a.level_step * tile.bytes[y * a.columns + x];
  }
}

/** Combine visible cells into screen columns in linear power, keeping gaps empty. */
export function profile(tiles, area) {
  const scale = axes(area), columns = new Map();
  for (const { bytes, about: a } of tiles) {
    const power = Array.from({ length: 256 }, (_, n) => 10 ** ((a.level_low + n * a.level_step) / 10));
    const first = Math.max(0, Math.round((area.t0 - a.first_row_second) / a.row_seconds));
    const end = Math.min(a.rows, Math.ceil((area.t1 - a.first_row_second) / a.row_seconds + 0.5));
    for (let i = 0; i < a.columns; i++) {
      const hz = a.low_hz + i * a.bin_hz, half = a.bin_hz / 2;
      if (hz + half <= area.f0 || hz - half >= area.f1 || first >= end) continue;
      const x = Math.max(0, Math.min(WIDTH - 1, Math.floor(scale.x(hz))));
      const col = columns.get(x) || { x, sum: 0, peak: 0, n: 0, step: scale.x(hz + a.bin_hz) - scale.x(hz) };
      for (let j = first; j < end; j++) {
        const p = power[bytes[j * a.columns + i]];
        col.sum += p;
        col.peak = Math.max(col.peak, p);
        col.n++;
      }
      columns.set(x, col);
    }
  }
  return [...columns.values()].sort((a, b) => a.x - b.x).map(({ x, step, sum, n, peak }) =>
    ({ x, step, mean: 10 * Math.log10(sum / n), peak: 10 * Math.log10(peak) }));
}

/** Keep the profile, power scale, pointer and optional reference cursors on the same axes. */
export function spectrumSlice(start) {
  const pointer = svg("path", { stroke: "white", fill: "none", "stroke-dasharray": "4 3" });
  const reference = svg("path", { stroke: "#ffce48", fill: "none" });
  const cursor = svg("path", { stroke: "currentColor" });
  const lines = svg("g");
  const readout = h("div", { class: "small", role: "group", "aria-label": "Pointer reading" });
  const strip = h("span", { style: { display: "inline-block", width: "120px", height: "10px" } });
  const low = h("span"), high = h("span");
  const plot = svg("svg", { viewBox: `0 0 ${WIDTH} 80`, preserveAspectRatio: "none", role: "img",
    "aria-label": "Visible spectrum mean and peak hold", width: "100%", height: 80 }, lines, cursor);
  const element = h("div", {}, plot, h("div", { class: "small" }, "Mean (solid) · Peak hold (dashed) · ", low, " ", strip, " ", high), readout);
  let anchor, previous, series = [], area, tiles = [];
  function draw(view, pieces, settings) {
    area = view;
    tiles = pieces;
    if (pieces !== previous) {
      previous = pieces;
      series = profile(pieces, area);
      clear();
    }
    element.hidden = !series.length;
    const { floor, ceiling } = settings;
    low.textContent = `${floor}`;
    high.textContent = `${ceiling} dBFS`;
    const ramp = colours(settings, { level_low: floor, level_step: (ceiling - floor) / 255 });
    strip.style.background = `linear-gradient(to right, ${ramp.map(([r, g, b]) => `rgb(${r},${g},${b})`).join(",")})`;
    lines.replaceChildren(...["mean", "peak"].map((name) => {
      let last = -Infinity;
      const path = series.map(({ x, step, [name]: value }) => {
        const y = Math.min(78, Math.max(2, 78 - 76 * (value - floor) / (ceiling - floor)));
        const pen = x - last > Math.ceil(step) ? "M" : "L";
        last = x;
        return `${pen}${x} ${y.toFixed(1)}h1`;
      });
      return svg("path", { d: path.join(""), fill: "none", stroke: "currentColor", "stroke-width": 1.5,
        "stroke-dasharray": name === "peak" ? "5 3" : undefined });
    }));
  }
  function clear() {
    for (const line of [cursor, pointer, reference]) line.removeAttribute("d");
    readout.textContent = "";
  }
  function point(x, y, pin = false) {
    const scale = axes(area), hz = scale.hz(x), t = scale.second(y);
    if (pin) anchor = { hz, t };
    const df = hz - (anchor?.hz ?? (area.f0 + area.f1) / 2);
    const db = tiles.map((tile) => cell(tile, hz, t)).find(Number.isFinite);
    const instant = start ? new Date(Date.parse(start) + t * 1000) : null;
    // Keep the exact UTC reference for comparing measurements across viewers.
    const clock = instant ? `${zone() === "UTC" ? "" : `${full(instant)} · `}${instant.toISOString()}` : "Time unknown";
    readout.textContent = `${(hz / 1e6).toFixed(6)} MHz · Δf ${df.toFixed(1)} Hz · ${t.toFixed(5)} s · ${clock} · ${db == null ? "No data" : `${db.toFixed(1)} dBFS`}`;
    pointer.setAttribute("d", `M${x} 0V${HEIGHT}M0 ${y}H${WIDTH}`);
    cursor.setAttribute("d", `M${x} 0V80`);
    if (anchor) {
      readout.textContent += ` · Δt ${(t - anchor.t).toFixed(5)} s`;
      const ticks = [anchor.hz, 2 * anchor.hz, 3 * anchor.hz, anchor.hz - df, anchor.hz + 2 * df, anchor.hz - 2 * df];
      reference.setAttribute("d", `M0 ${scale.y(anchor.t)}H${WIDTH}` + ticks.filter((f) => f >= area.f0 && f <= area.f1).map((f) => `M${scale.x(f)} 0V${HEIGHT}`).join(""));
    }
  }
  return { element, pointer, reference, draw, point, clear, reset() { anchor = null; clear(); } };
}
