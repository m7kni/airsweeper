// Keep the reference independent of the survey's signal names and tuning plan.
import { get } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { note } from "../../core/parts.js";

let expanded = false;

/** Show the visible part of each band on the trace scale, but list its true edges. */
export function referenceBands(low, high, signal, table) {
  const body = h("div", { class: "sweep-detectors" });
  const panel = h("details", { open: expanded }, h("summary", {}, "Reference band plan"), body);
  const percent = (n) => `${100 * n / (high - low)}%`;
  panel.addEventListener("toggle", async () => {
    if (signal.aborted) return;
    expanded = panel.open;
    if (!expanded || body.hasChildNodes()) return;
    body.append(note("Reading the reference plan…"));
    try {
      const { country, bands } = await get("/bands", { low, high }, signal);
      if (!bands.length) {
        body.replaceChildren(note(`The ${country} plan has no entries in this range.`));
        return;
      }
      const strip = h("div", { "aria-hidden": "true", style: { position: "relative", height: "14px" } });
      const rows = bands.map((band, i) => {
        const start = Math.max(low, band.low_hz);
        const end = Math.min(high, band.high_hz);
        const colour = i % 2 ? "var(--s2)" : "var(--s1)";
        strip.append(h("span", { title: band.name, style: { position: "absolute", height: "100%",
          left: percent(start - low), width: percent(end - start), background: colour } }));
        return [h("span", {}, h("span", { "aria-hidden": "true", style: { color: colour } }, "■ "), band.name),
          `${band.low_hz / 1e6} to ${band.high_hz / 1e6}`, band.types.map((t) => t.label).join(", ") || "Not listed",
          band.raster_hz ? `${band.raster_hz / 1000} kHz` : "Not listed", band.source || "Not listed"];
      });
      body.replaceChildren(strip, h("p", { class: "small quiet" },
        `Reference: ${country}. Blank space means no entry. Upper edges are excluded. These are expectations, not detections or planned visits.`),
        table("Reference bands", ["Band", "Range (MHz)", "Expected types", "Channel spacing", "Source"], rows));
    } catch (error) {
      if (!signal.aborted) body.replaceChildren(note(error.message));
    }
  });
  return panel;
}
