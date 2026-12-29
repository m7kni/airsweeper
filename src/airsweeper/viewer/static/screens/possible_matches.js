// Ask for metadata only, and only when someone chooses a recording or visit.
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { mhz, seconds } from "../core/format.js";
import { button, note } from "../core/parts.js";
import { table } from "../core/rows.js";

function show(bounds, signal) {
  const results = h("div", { role: "status", style: { "min-width": "0" } });
  const box = inform("Possible call matches",
    h("p", {}, `${bounds.from} to ${bounds.to}`),
    h("p", {}, `${mhz(bounds.low)} to ${mhz(bounds.high)}`),
    note("These calls overlap in time and fall in the band. They may come from another source."), results);
  box.style.width = "min(880px, 94vw)";
  const stop = new AbortController();
  box.addEventListener("close", () => stop.abort());
  const active = AbortSignal.any([signal, stop.signal]);
  async function load(after) {
    results.textContent = "Looking for calls…";
    try {
      const page = await get("/sweep/possible-calls", { ...bounds, after }, active);
      results.replaceChildren(page.calls.length ? table({ label: "Possible matches", rows: page.calls, columns: [
        { label: "Result", cell: () => "Possible match" },
        { label: "Start (UTC)", cell: (r) => r.t },
        { label: "Frequency", cell: (r) => mhz(r.freq_hz) },
        { label: "Length", cell: (r) => seconds(r.seconds) },
        { label: "Type", cell: (r) => r.type || "Unknown" },
      ] }) : "No possible matches in the search copy.",
      h("div", { class: "acts" },
        after > 0 && button("Previous 50", () => load(Math.max(0, after - 50))),
        page.after != null && button("Next 50", () => load(page.after))));
    } catch (error) {
      if (!active.aborted) results.textContent = error.message;
    }
  }
  load(0);
}

/** Use the recording's usable band, or the width saved for this one survey visit. */
export function possibleMatches(row, signal) {
  const from = row.start ?? row.at;
  if (!from || !(row.seconds > 0)) return null;
  let { low_hz: low, high_hz: high, end: to } = row;
  if (row.at) {
    if (row.width_hz == null || row.width_hz < 0) return null;
    low = row.hz - Math.ceil(row.width_hz / 2);
    high = row.hz + Math.ceil(row.width_hz / 2);
    // The API stamps UTC to six places. Date alone would lose the last three digits.
    const [digits, exponent = 0] = String(row.seconds).split("e");
    const micros = Number(from.slice(-7, -1)) + Math.ceil(Number(`${digits}e${Number(exponent) + 6}`));
    const end = Date.parse(from.slice(0, 19) + "Z") + Math.floor(micros / 1e6) * 1000;
    to = `${new Date(end).toISOString().slice(0, 19)}.${String(micros % 1e6).padStart(6, "0")}Z`;
  }
  if (low == null || high == null || !to || to === from) return null;
  low = Math.max(0, low);
  return button("Find possible calls", () => show({ from, to, low, high }, signal), { cls: "small" });
}
