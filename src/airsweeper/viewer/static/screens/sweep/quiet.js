// These are measurements of a tuning, not a claim that a channel is empty.
import { h } from "../../core/dom.js";
import { count, hz, mhz } from "../../core/format.js";
import { field, note } from "../../core/parts.js";
import { tableExport } from "../../core/table_export.js";

function result({ centre_hz, radio, rate_hz, usable_hz, report: r }) {
  const half = Math.floor(usable_hz / 2);
  const lines = r.faint.map((line) => `${mhz((line.low_hz + line.high_hz) / 2)} (${line.over_db.toFixed(0)} dB)`);
  return h("article", { class: "card" },
    h("div", { class: "acts" },
      h("h3", { class: "grow" }, `${mhz(centre_hz - half)} to ${mhz(centre_hz + half)} · ${radio}`),
      h("strong", {}, r.answer)),
    h("p", { class: "quiet" }, `${count(r.recordings)} of ${count(r.expected)} recordings averaged · ${hz(rate_hz)} sample rate`),
    h("p", {}, r.verdict ? `Measured: ${r.verdict}.` : "No detection limit available."),
    lines.length > 0 && h("p", {}, `Only in the average: ${lines.join(", ")}.`));
}

export function quiet(rows, p, url) {
  const columns = [["centre", "Centre"], ["radio", "Receiver"], ["rate", "Sample rate"], ["width", "Usable width"]];
  const sort = field("Sort quiet channels", { name: "quiet-order", value: p.table_order || "centre",
    options: columns.flatMap(([key, name]) => [[key, `${name} · ascending`], [`-${key}`, `${name} · descending`]]),
    on: { change: ({ target }) => { location.hash = url({ table_order: target.value }); } } });
  return h("section", {}, h("h2", {}, "Quiet channels"), h("div", { class: "controls" }, sort),
    h("p", { class: "quiet" }, "Quiet means no signals above the measured limits in at least two complete recordings. Missing visits, faults or known signals rule out quiet. Short bursts and signals at other times can be missed."),
    rows.length ? rows.map(result) : note("Not enough data. No measurements saved for this sweep."),
    tableExport("sweep-quiet-channels", rows));
}
