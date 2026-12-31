import { get } from "./api.js";
import { h } from "./dom.js";

const states = {
  missing: "Not in the extra folder",
  not_executable: "Not executable",
  wrong_processor: "Wrong processor type",
  missing_library: "Missing library or interpreter",
  wrong_version: "Wrong version",
  ready: "Ready",
};
const kitStates = { missing: "Kit not installed", invalid: "Invalid kit files", installed: "Kit installed (files only)" };
const sources = { installed: "Using the installed copy", extra: "Using the extra copy", missing: "No copy in use" };

/** Inspect this viewer only, on demand. Nothing here installs a program or changes a reader. */
export function extraDecoders(signal, reader, title = "Extra decoder status") {
  const status = h("p", { role: "status" });
  const rows = h("ul", { "aria-label": title });
  const details = h("details", {}, h("summary", {}, title), status, rows);
  let flight;
  details.addEventListener("toggle", async () => {
    flight?.abort();
    if (!details.open || signal.aborted) return;
    flight = new AbortController();
    const active = AbortSignal.any([signal, flight.signal]);
    rows.replaceChildren();
    status.textContent = "Checking extra decoders on this viewer…";
    try {
      const { programs } = await get("/operations/decoders", {}, active);
      if (active.aborted) return;
      const shown = reader ? programs.filter((one) => one.readers.includes(reader)) : programs;
      rows.replaceChildren(...shown.map((one) => h("li", {},
        h("strong", {}, one.program), `: ${(one.local_kit ? kitStates[one.extra_state] : undefined) ?? states[one.extra_state] ?? "Unknown state"}`,
        !one.local_kit && sources[one.source] && ` · ${sources[one.source]}`,
        !reader && h("div", {}, `Affected readers: ${one.readers.join(", ")}`),
        h("div", {}, one.action))));
      status.textContent = shown.length ? "Extra decoder status on this viewer." : "No extras reported here.";
    } catch (error) {
      if (active.aborted) return;
      status.textContent = error.status === 403 ? "Only the viewer owner can check extra decoders."
        : error.status === 404 ? "This viewer does not report extra decoder status."
        : "Extra decoder status could not be checked. Close and reopen to try again.";
    }
  });
  return details;
}
