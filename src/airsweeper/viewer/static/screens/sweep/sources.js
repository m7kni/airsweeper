// A source number identifies a recording only within the saved survey.
import { link } from "../../core/address.js";
import { get } from "../../core/api.js";
import { h } from "../../core/dom.js";
import { count, mhz, seconds } from "../../core/format.js";
import { button, note } from "../../core/parts.js";
import { tableExport } from "../../core/table_export.js";
import { full } from "../../core/time.js";
import { sortHeading } from "./history.js";

const address = (snapshot, recording, peak, offset) =>
  link("sweep", { tab: "sources", filters: { snapshot, recording, peak, offset } });

export function sourceLink(snapshot, recording) {
  if (recording == null) return "Not linked";
  const href = address(snapshot, recording);
  // History can also open on this recording itself. No navigation then closes the dialog.
  const click = (e) => {
    if (location.hash === href) e.currentTarget.closest("dialog")?.close();
  };
  return h("a", { href, on: { click } }, `Recording ${recording}`);
}

export async function sources(snapshot, p, ctx, table, pages, history, url) {
  const { signal } = ctx;
  const path = `/sweep/${snapshot}/sources`;
  const offset = Number(p.offset || 0);
  const one = p.recording;
  if (one && !/^[1-9]\d{0,5}$/.test(one)) throw new Error("Choose a recording in this sweep.");
  const data = one ? await get(`${path}/${one}`, { peak: p.peak }, signal) :
    await get(path, { offset, sort: p.table_order }, signal);
  const rows = one ? [data.source] : data.sources;
  if (!rows.length) return note("No recording links on this page. Older sweeps need importing again.");
  const columns = [["recording", "Source"], ["state", "State"], ["samples", "Samples"], ["found", "Found"], ["radio", "Radio"],
    ["start", "Started"], ["centre", "Centre"], ["seconds", "Length"], ["stage", "Stage"]];
  const headings = columns.map(([name, text]) => one ? text : sortHeading(name, text, p.table_order, url, "sources"));
  const body = h("section", {},
    h("h3", {}, one ? `Recording ${one}` : "Source recordings"),
    one && h("a", { href: address(snapshot, null, null, Math.floor((Number(one) - 1) / 50) * 50) }, "All source recordings"),
    h("p", { class: "quiet" }, "Sample presence was checked at import, not for playback. Found excludes peaks inside other signals."),
    table("Source recordings", headings, rows.map((r) => [one ? r.recording : sourceLink(snapshot, r.recording), r.state,
      r.samples_present ? "Present" : "Unavailable", count(r.observations), r.radio, full(r.start_t),
      mhz(r.centre_hz), seconds(r.seconds), r.stage || "Unknown"])), tableExport("sweep-source-recordings", rows));
  if (!one) {
    body.append(pages(offset, data.next, (at) => ctx.go(url({ offset: at }))));
    return body;
  }
  body.append(h("h3", {}, "Observations"), data.peaks.length ?
    table("Observations", ["Observation", "Frequency", "Inside another signal", "Signal"], data.peaks.map((r) =>
      [r.peak, mhz(r.hz), r.inside ? "Yes" : "No",
        r.signal ? button("Signal history", () => history(r.signal), { cls: "link small" }) : "Not grouped"])) :
    note("No observations on this page. This does not establish silence."));
  if (p.peak) body.append(h("a", { href: address(snapshot, one) }, "First observations "));
  if (data.next) body.append(h("a", { href: address(snapshot, one, data.next) }, "Next observations"));
  return body;
}
