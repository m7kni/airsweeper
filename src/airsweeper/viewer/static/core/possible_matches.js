// Ask for metadata only, and only when someone chooses a recording or visit.
import { link } from "./address.js";
import { get } from "./api.js";
import { inform } from "./dialog.js";
import { h } from "./dom.js";
import { mhz, seconds } from "./format.js";
import { anchor, button, note } from "./parts.js";
import { table } from "./rows.js";

function show(bounds, signal) {
  const results = h("div", { role: "status", tabindex: "-1", style: { "min-width": "0" } });
  const box = inform("Possible call matches",
    h("p", {}, `${bounds.from} to ${bounds.to}`),
    h("p", {}, `${mhz(bounds.low)} to ${mhz(bounds.high)}`),
    note("These calls overlap in time and fall in the band. They may come from another source."), results);
  box.style.width = "min(880px, 94vw)";
  const stop = new AbortController();
  box.addEventListener("close", () => stop.abort());
  const active = AbortSignal.any([signal, stop.signal]);
  const previous = [];
  async function load(after, backwards = false) {
    // A reply must not move focus back if the user has tabbed to Close.
    if (results.contains(document.activeElement)) results.focus({ preventScroll: true });
    results.textContent = "Looking for calls…";
    try {
      const page = await get("/sweep/possible-calls", { ...bounds, after, links: 1 }, active);
      if (!box.open || active.aborted) return;
      const back = previous.length > 0 && button("Previous 50", () => load(previous.pop(), true));
      const next = page.after != null && button("Next 50", () => {
        previous.push(page.start);
        load(page.after);
      });
      results.replaceChildren(page.calls.length ? table({ label: "Possible matches", rows: page.calls, columns: [
        { label: "Result", cell: () => "Possible match" },
        { label: "Start (UTC)", cell: ({ t, freq_hz, item }) => item?.key && item.recording
          ? anchor(t, link("calls", { item: { key: item.key, rec: item.recording } }), {
            cls: "", aria: `Open possible call at ${t}, ${mhz(freq_hz)}`,
          }) : t },
        { label: "Frequency", cell: (r) => mhz(r.freq_hz) },
        { label: "Length", cell: (r) => seconds(r.seconds) },
        { label: "Type", cell: (r) => r.type || "Unknown" },
      ] }) : "No possible matches in the search copy.", h("div", { class: "acts" }, back, next));
      if (document.activeElement === results) {
        const target = backwards ? back || next : next || back;
        if (target) target.focus();
      }
    } catch (error) {
      if (box.open && !active.aborted) results.textContent = error.message;
    }
  }
  load();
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
