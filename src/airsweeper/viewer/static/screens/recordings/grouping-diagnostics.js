// A read-only histogram from the last completed grouping, separate from job controls.
import { get } from "../../core/api.js";
import { h, svg } from "../../core/dom.js";
import { count } from "../../core/format.js";
import { region } from "../../core/states.js";

const PATH = "/calls/grouping-diagnostics";
const range = (end) => end === null ? "Over 60 s" : end === 0.5 ? "Up to 0.5 s" : `Over ${end - 0.5} s to ${end} s`;

function histogram({ limit_seconds: limit, buckets }) {
  const regular = buckets.filter(({ through_seconds: end }) => end !== null);
  const peak = Math.max(0, ...regular.map((bin) => bin.count));
  const overflow = buckets.find(({ through_seconds: end }) => end === null)?.count;
  const x = limit * 2;
  return [
    h("p", {}, Number.isFinite(limit) ? `Pause limit used: ${limit} s${peak > 0 ? " (dashed line)" : ""}` : "Pause limit not recorded for this build."),
    peak > 0 && h("div", {},
      h("p", {}, `Tallest bar: ${count(peak)} ${peak === 1 ? "pause" : "pauses"}`),
      svg("svg", { viewBox: "0 0 120 100", width: "100%", height: 110, preserveAspectRatio: "none", role: "img", "aria-label": "Pause histogram" },
        regular.map(({ through_seconds: end, count: n }) => {
          const height = (n / peak) * 95;
          return svg("rect", { x: end * 2 - 1, y: 99 - height, width: 0.85, height, fill: "currentColor", opacity: 0.7 });
        }),
        svg("path", { d: "M0 99H120", stroke: "currentColor", "vector-effect": "non-scaling-stroke" }),
        Number.isFinite(limit) && svg("path", { d: `M${x} 0V99`, stroke: "currentColor", "stroke-width": 2,
          "vector-effect": "non-scaling-stroke", "stroke-dasharray": "4 3" })),
      h("div", { class: "acts", style: { "justify-content": "space-between" } }, h("span", {}, "0 s"), h("span", {}, "60 s"))),
    overflow !== undefined && h("p", {}, `Over 60 s: ${count(overflow)} ${overflow === 1 ? "pause" : "pauses"} (not plotted).`),
    h("details", {}, h("summary", {}, "Pause counts"), h("table", {},
      h("caption", {}, "Pause counts by half-second range"),
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, "Pause length"), h("th", { scope: "col" }, "Pauses"))),
      h("tbody", {}, buckets.map(({ through_seconds: end, count: n }) =>
        h("tr", {}, h("th", { scope: "row" }, range(end)), h("td", {}, count(n))))))),
  ];
}

function show(data) {
  const status = (text) => h("p", { role: "status" }, text);
  if (!data?.available || !Array.isArray(data.histograms)) return status("Pause diagnostics are unavailable in this viewer or search copy.");
  const { histograms, has_windows: windows } = data;
  if (!histograms.length) return status(windows === false ? "No conversations have been grouped yet." : "No inter-call pauses have been measured yet.");
  const output = h("div");
  const choice = h("select", { on: { change: draw } }, histograms.map(({ mode, reason }, i) =>
    h("option", { value: i }, `${mode.toUpperCase()} · ${reason}`)));
  function draw() { output.replaceChildren(...histogram(histograms[choice.selectedIndex]).filter(Boolean)); }
  draw();
  return [
    h("p", {}, "Pauses between calls observed on nearby tunings in the same recording. A pause may be measured even if it separates two conversations."),
    data.truncated && status("Only the first complete histograms are shown."),
    h("label", {}, "Mode and grouping reason ", choice), output,
  ];
}

/** Load only on opening, so an old viewer or slow diagnostics cannot hold up Operations. */
export function groupingDiagnostics(ctx) {
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    async load(signal) {
      try { return await get(PATH, {}, signal); }
      catch (error) {
        if (error.status !== 404) throw error;
        return null;
      }
    },
    show,
  });
  const panel = h("details", { class: "card" }, h("summary", {}, "Conversation pause diagnostics"), part.node);
  let loaded = false;
  panel.addEventListener("toggle", () => {
    if (!panel.open || loaded || ctx.signal.aborted) return;
    loaded = true;
    part.reload();
  });
  return panel;
}
