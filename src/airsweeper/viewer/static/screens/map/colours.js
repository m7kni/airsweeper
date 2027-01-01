import { h } from "../../core/dom.js";
import { field } from "../../core/parts.js";

const measures = {
  altitude_m: ["Height", "m"], speed_kmh: ["Speed", "km/h"], snr_db: ["SNR", "dB"], age: ["Age at replay time", "min"],
};
const unknown = { "--station-colour": "var(--ink-2)" };
const tone = (hue) => ({ "--station-hue": hue });
const ticks = new Intl.NumberFormat("en-GB", { maximumSignificantDigits: 5 });
const protocol = (p) => p.type || p.format;

/** Data-driven endpoints, clipping isolated extremes only when enough reports are visible. */
export function colourRange(values) {
  const ordered = values.filter(Number.isFinite).sort((a, b) => a - b);
  if (!ordered.length) return [];
  const edge = Math.floor(ordered.length * 0.05);
  return [ordered[edge], ordered[ordered.length - 1 - edge]];
}

/** A colour control and its legend. Pass all viewport reports, even those in clusters. */
export function mapColours(points, stationInk, redraw) {
  const names = [...new Set(points.map(protocol).filter(Boolean))].sort();
  const protocols = new Map(names.map((name, i) => [name, tone((i * 137.508 + 220) % 360)]));
  const legend = h("ul", { class: "map-legend", "aria-label": "Map colour legend", hidden: true });
  let mode = "station", reference, low, high, signature = "";
  const control = field("Colour by", { name: "colour", options: [["station", "Station"],
    ...Object.entries(measures).map(([name, [label]]) => [name, label]), ["protocol", "Protocol"]],
    on: { change: ({ target }) => { mode = target.value; redraw(); } } });
  const value = (p) => mode === "age" ? Math.max(0, (reference - Date.parse(p.t)) / 60_000) : p[mode];
  const shade = (n) => tone(240 * (1 - (high === low ? 0.5 : Math.min(1, Math.max(0, (n - low) / (high - low))))));
  function show(entries) {
    const next = JSON.stringify(entries);
    if (signature === next) return;
    signature = next;
    legend.replaceChildren(...entries.map(([text, style]) =>
      h("li", { style }, h("i", { "aria-hidden": "true" }), text)));
  }
  function update(visible, time) {
    legend.hidden = mode === "station";
    if (legend.hidden) return;
    if (!visible.length) return show([["No visible reports", unknown]]);
    if (mode === "protocol") {
      const present = new Set(visible.map(protocol));
      const entries = names.filter((name) => present.has(name)).map((name) => [name, protocols.get(name)]);
      if (present.has(undefined) || present.has(null) || present.has("")) entries.push(["Unknown protocol", unknown]);
      return show(entries);
    }
    reference = Date.parse(time);
    const values = visible.map(value);
    [low, high] = colourRange(values);
    const [, unit] = measures[mode];
    const entries = [];
    if (low !== undefined) {
      const ends = low === high ? [low] : [low, low / 2 + high / 2, high];
      const clipped = values.some((v) => v < low || v > high);
      for (const [i, n] of ends.entries()) {
        const prefix = clipped && ends.length > 1 ? i === 0 ? "≤ " : i === ends.length - 1 ? "≥ " : "" : "";
        entries.push([`${prefix}${ticks.format(n)} ${unit}`, shade(n)]);
      }
      if (clipped && ends.length === 1) entries.push(["Other values use the same colour", shade(low)]);
    }
    if (values.some((v) => !Number.isFinite(v))) entries.push(["Unknown", unknown]);
    show(entries);
  }
  return { control, legend, update, station: () => mode === "station", paint(p) {
    if (mode === "station") return stationInk(p.station);
    if (mode === "protocol") return protocols.get(protocol(p)) || unknown;
    const n = value(p);
    return Number.isFinite(n) && low !== undefined ? shade(n) : unknown;
  } };
}
