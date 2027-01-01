// Navigation and tables for saved-sweep comparisons and detector aggregates.
import { get } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { redraw } from "../../core/focus.js";
import { count, mhz } from "../../core/format.js";
import { anchor, field, note } from "../../core/parts.js";
import { tableExport } from "../../core/table_export.js";
import { full } from "../../core/time.js";

const faultClasses = ["timeout", "missing tool", "tool failure", "other", "multiple"];
const states = ["ran", "found", "failed", "disabled", "not examined"];
const label = (s) => `${full(s.imported)} · ${s.radios.join(", ")} · ${s.id.slice(0, 8)}`;

/** Keep column sorting in the address and expose the active direction to assistive technology. */
export function sortHeading(name, text, order, url, table, filter = "table_order") {
  const state = order === name ? "ascending" : order === `-${name}` ? "descending" : undefined;
  return h("th", { scope: "col", "aria-sort": state }, h("a", {
    href: url({ [filter]: order === name ? `-${name}` : name }), "data-name": `sort ${table} ${name}`,
  }, text, state && h("span", { "aria-hidden": "true" }, state === "ascending" ? " ↑" : " ↓")));
}

export function snapshotControls(snapshot, entries, p, url, ctx) {
  const { snapshots, next } = entries;
  const options = snapshots.map((s) => [s.id, label(s)]);
  if (!snapshots.some((s) => s.id === snapshot.id)) options.unshift([snapshot.id, label(snapshot)]);
  const offset = Number(p.snapshot_offset || 0);
  if (options.length < 2 && !next && !offset) return null;
  const baseline = p.baseline || (ctx.tab === "diff" ? snapshots.find((s) => s.id !== snapshot.id)?.id : undefined);
  const jump = (at) => url({ snapshot_offset: at || undefined, offset: p.offset, baseline });
  return h("div", { class: "controls" }, field("Saved sweep", { id: "saved-sweep", options, value: snapshot.id,
    on: { change: ({ target }) => {
      const id = target.value;
      target.value = snapshot.id;
      redraw(() => ctx.go(url({ snapshot: id, a: undefined, b: undefined, cell: undefined, radio: undefined,
        receiver: undefined, slice: undefined, detector: undefined, affected_offset: undefined,
        summary_offset: undefined, recording: undefined, peak: undefined, baseline: undefined })));
    } } }),
    offset > 0 && anchor("Previous saved sweeps", jump(Math.max(0, offset - 50)), { cls: "small" }),
    next != null && anchor("More saved sweeps", jump(next), { cls: "small" }));
}

export async function snapshotChanges(snapshot, entries, p, url, ctx, table, pages) {
  const others = entries.snapshots.filter((s) => s.id !== snapshot.id);
  const baseline = p.baseline || others[0]?.id;
  const options = others.map((s) => [s.id, label(s)]);
  if (baseline && !others.some((s) => s.id === baseline)) options.unshift([baseline, `Saved sweep ${baseline.slice(0, 8)}`]);
  if (!baseline) return note("Choose another page of saved sweeps to compare.");
  const offset = Number(p.offset || 0);
  const { changes, next } = await get(`/sweep/${snapshot.id}/diff`, { baseline, offset }, ctx.signal);
  const power = (v) => v == null ? "Not comparable" : `${v > 0 ? "+" : ""}${v.toFixed(1)} dB`;
  const occupancy = (v) => v == null ? "Not comparable" : `${v > 0 ? "+" : ""}${(v * 100).toFixed(2)} pp`;
  return h("section", { class: "card" }, h("h2", {}, "Snapshot changes"),
    field("Compare with saved sweep", { id: "comparison-sweep", options, value: baseline,
      on: { change: ({ target }) => redraw(() => ctx.go(url({ baseline: target.value }))) } }),
    h("p", { class: "quiet" }, "Changes are the selected sweep minus the comparison sweep, using the combined visible lists without Signals tab filters. Results match by exact frequency and stored type, not by transmitter. New and vanished mean absent from one list; coverage may differ."),
    h("p", { class: "quiet" }, "Peak level compares dB above the floor on the strongest shared receiver. Estimated occupancy is on-air share weighted by the fraction of analysed visits that heard the signal. Repeated keys and missing measurements are not comparable."),
    changes.length ? table("Snapshot changes", ["Frequency", "Type", "Change", "Receiver", "Peak level change", "Occupancy change"],
      changes.map((r) => [mhz(r.hz), r.type, ({ new: "New", vanished: "Vanished", shifted: "Shifted" })[r.change], r.radio || "—",
        power(r.power_delta_db), occupancy(r.occupancy_delta)])) : note("No comparable changes on this page."),
    tableExport("sweep-snapshot-changes", changes), pages(offset, next, (at) => ctx.go(url({ offset: at, baseline }))));
}

function outcomeFilter(p, url, ctx) {
  const select = (title, name, options) => field(title, { name, value: p[name],
    options: [["", "Any"], ...options.map((v) => [v, v])] });
  return h("form", { class: "controls", on: { submit(event) {
    event.preventDefault();
    ctx.go(url({ ...Object.fromEntries(new FormData(event.target)), summary_offset: undefined, affected_offset: undefined }));
  } } }, select("Detector state", "state", states), select("Fault class", "fault", faultClasses),
    h("button", { class: "btn" }, "Apply outcome filters"));
}

export async function detectorHistory(root, p, url, ctx, table, pages, renderSlice) {
  const { state, fault, detector } = p;
  const summaryOffset = Number(p.summary_offset || 0);
  const affectedOffset = Number(p.affected_offset || 0);
  const [summary, affected] = await Promise.all([
    get(`${root}/outcomes/summary`, { state, fault, offset: summaryOffset }, ctx.signal),
    detector && get(`${root}/outcomes/slices`, { detector, state, fault, offset: affectedOffset }, ctx.signal),
  ]);
  const { total, detectors, next } = summary;
  const slice = total ? renderSlice(await get(`${root}/outcomes`, { slice: p.slice }, ctx.signal), url) : null;
  const heading = ["Detector", "Stage", "Ran", "Found", "Hit rate", "Failed", "Disabled", "Not examined", "Total count", "Faults", "Recorded slices", "Drill-down"];
  const hitRate = (r) => r.ran ? `${+(100 * r.found / r.ran).toFixed(1)}%` : "Unknown";
  const aggregate = h("section", { class: "card" }, h("h2", {}, "Detector summary"),
    h("p", { class: "quiet" }, `Across ${count(total)} saved slices in this sweep. Found is the number of successful slices with findings; hit rate is found divided by ran. Total count adds findings and faults. Missing outcome rows do not count as examined or not examined.`),
    outcomeFilter(p, url, ctx),
    detectors.length ? table("Detector summary", heading, detectors.map((r) => [r.detector, r.stage,
      count(r.ran), count(r.found), hitRate(r), count(r.failed), count(r.disabled), count(r.not_examined),
      count(r.total_count), r.faults.join(", ") || "None", count(r.recorded),
      anchor(`Slices for ${r.detector}`, url({ detector: r.detector, affected_offset: undefined, slice: undefined }), { cls: "small" })])) :
      note(state || fault ? "No detectors match these filters." : "No detector outcomes were saved. Import the survey again to include them."),
    tableExport("sweep-detector-summary", detectors),
    pages(summaryOffset, next, (at) => ctx.go(url({ summary_offset: at }))));
  const drill = affected && h("section", { class: "card" }, h("h2", {}, `Affected slices · ${detector}`),
    anchor("Clear affected slices", url({ detector: undefined, affected_offset: undefined }), { cls: "small" }),
    affected.slices.length ? table("Affected slices", ["Slice", "Started", "Centre", "Radio", "State", "Count", "Fault"],
      affected.slices.map((r) => [anchor(`Slice ${r.position}`, url({ slice: r.position }), { cls: "small" }),
        r.start_t ? full(r.start_t) : "Unknown", mhz(r.centre_hz), r.radio, r.state, count(r.count), r.fault || "None"])) :
      note("No slices match these filters."),
    tableExport("sweep-affected-slices", affected.slices),
    pages(affectedOffset, affected.next, (at) => ctx.go(url({ affected_offset: at }))));
  return p.slice ? [slice, aggregate, drill] : [aggregate, drill, slice];
}
