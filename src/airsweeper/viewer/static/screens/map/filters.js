import { h } from "../../core/dom.js";
import { button, field, fieldErrors } from "../../core/parts.js";
import { megahertz, retype } from "../../core/results.js";

const HOUR = 3600_000;
const one = (value) => value?.length === 1 ? value[0] : "";
const typed = (filters) => (filters.q || []).join(" ").trim();

/** The service identifies complete typed clauses, including quoted values and units. */
function replace(filters, updates, parts, names) {
  let q = typed(filters);
  const spans = new Map();
  for (const { at, filter } of parts) {
    if (names.some((name) => Object.hasOwn(filter, name))) spans.set(at[0], at);
  }
  for (const at of [...spans.values()].sort((a, b) => b[0] - a[0])) q = retype(q, at);
  return { ...filters, ...updates, q };
}

/** Set or clear the drawn area without touching words, identity or other Search filters. */
export function areaFilters(filters, parts, clause) {
  const next = replace(filters, {}, parts, ["bbox", "near"]);
  return { ...next, q: [next.q, clause].filter(Boolean).join(" ") };
}

function frequency(text) {
  const match = /^(\d+(?:[.,]\d+)?)?\s*\.\.\s*(\d+(?:[.,]\d+)?)?$/.exec(text);
  const hz = (v) => {
    if (!/^\d+(?:[.,]\d+)?$/.test(v)) throw new Error("Use a frequency in MHz, or a range such as 153..154.");
    const value = megahertz(v);
    if (!Number.isSafeInteger(value)) throw new Error("Use a smaller frequency.");
    return value;
  };
  if (!match) return hz(text);
  const [, low, high] = match;
  if (!low && !high) throw new Error("Enter at least one frequency.");
  const a = low ? hz(low) : "", b = high ? hz(high) : "";
  if (low && high && a > b) throw new Error("The first frequency must be the lower one.");
  return a === b ? a : `${a}..${b}`;
}

function showFrequency(value) {
  if (/^\d+(?:~0)?$/.test(value)) return String(value.split("~")[0] / 1e6);
  if (/^\d*\.\.\d*$/.test(value)) return value.split("..").map((n) => n && n / 1e6).join("..");
  return "";
}

/** Edit only the filters the user changes, using the same address fields as Search. */
export function filterBar(filters, apply) {
  let parts = [], ready = !typed(filters);
  const time = field("Time", { name: "time-range", options: [
    ["", "Keep current range"], ["24", "Last 24 hours"], ["168", "Last 7 days"], ["all", "All time"],
  ] });
  const protocol = field("Protocol", { name: "map-protocol", value: (filters.type || []).join(", "),
    placeholder: "e.g. dmr-lrrp, aprs", spellcheck: "false" });
  const band = field("Frequency (MHz)", { name: "map-frequency", value: showFrequency(one(filters.freq)),
    placeholder: "Channel or range" });
  const t = time.querySelector("select"), p = protocol.querySelector("input"), f = band.querySelector("input");
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const errors = fieldErrors(problem);
  const clear = (params, names) => apply(replace(filters, params, parts, names));
  const noProtocol = button("Clear protocol", () => clear({ type: undefined }, ["types"]), { cls: "small", disabled: true });
  const noBand = button("Clear frequency", () => clear({ freq: undefined }, ["frequencies"]), { cls: "small", disabled: true });
  const noArea = button("Clear area", () => apply(areaFilters(filters, parts)), { cls: "small", disabled: true });
  const submitButton = h("button", { type: "submit", class: "btn small", disabled: !ready }, "Apply filters");
  function submit(event) {
    event.preventDefault();
    if (!ready) return;
    errors.clear();
    const updates = {}, names = [];
    if (t.value) {
      Object.assign(updates, { from: t.value === "all" ? undefined : new Date(Date.now() - Number(t.value) * HOUR).toISOString(), to: undefined });
      names.push("from", "to");
    }
    if (p.value !== p.defaultValue) {
      updates.type = [...new Set(p.value.split(",").map((part) => part.trim()).filter(Boolean))];
      names.push("types");
    }
    if (f.value !== f.defaultValue) {
      try {
        updates.freq = f.value.trim() ? frequency(f.value.trim()) : undefined;
      } catch (error) {
        errors.show(error.message, f);
        return;
      }
      names.push("frequencies");
    }
    if (names.length) clear(updates, names);
  }
  function read(found) {
    if (found) { parts = found; ready = true; }
    submitButton.disabled = !ready;
    const types = parts.flatMap(({ filter }) => filter.types || []);
    const frequencies = parts.flatMap(({ filter }) => filter.frequencies || []);
    noProtocol.disabled = !ready || (!filters.type?.length && !types.length);
    noBand.disabled = !ready || (!filters.freq?.length && !frequencies.length);
    noArea.disabled = !parts.some(({ filter }) => filter.bbox || filter.near);
    if (types.length && !filters.type?.length && p.value === p.defaultValue) p.defaultValue = [...new Set(types)].join(", ");
    if (frequencies.length === 1 && !filters.freq?.length && f.value === f.defaultValue) {
      const { hz, tolerance, low, high } = frequencies[0];
      if (hz !== undefined && !tolerance) f.defaultValue = showFrequency(String(hz));
      if (low !== undefined || high !== undefined) f.defaultValue = showFrequency(`${low ?? ""}..${high ?? ""}`);
    }
  }
  read();
  return { read, controls: h("form", { "aria-label": "Filter positions", on: { submit, input: errors.edited } },
    h("div", { class: "map-controls" }, time, protocol, band, submitButton, noProtocol, noBand, noArea), problem) };
}

/** Filter and sort the sidebar, without changing the set of reports shown on the map. */
export function stationList(groups, { selected, name, link, ink }) {
  const rows = new Map();
  for (const { who } of groups.values()) {
    if (selected && selected !== who.id) continue;
    const total = h("small", { class: "quiet" });
    const node = h("li", { style: ink(who) }, h("i", { "aria-hidden": "true" }), link(who), total);
    rows.set(who.id, { node, total, name: name(who), aliases: [who.name, who.value].filter(Boolean).join(" ") });
  }
  const unknown = h("li", {}, h("i", { class: "unattributed", "aria-hidden": "true" }), "Unknown sender");
  const legend = h("ul", { class: "map-legend" });
  const fit = { "max-width": "100%" };
  const search = field("Find a station", { name: "station-search", type: "search", style: fit, on: { input: arrange } });
  const sort = field("Sort stations", { name: "station-order", value: "latest", style: fit,
    options: [["name", "Name"], ["count", "Most points"], ["latest", "Latest report"]],
    on: { change: arrange } });
  const controls = h("div", { class: "map-controls" }, search, sort);
  const find = search.querySelector("input"), order = sort.querySelector("select");
  const empty = h("p", { class: "quiet small", role: "status", hidden: true }, "No stations match.");
  function arrange() {
    const text = find.value.trim().toLocaleLowerCase();
    const matches = (words) => words.toLocaleLowerCase().includes(text);
    const sorted = [...rows.values()].sort((a, b) => {
      const by = order.value === "count" ? b.n - a.n : order.value === "latest" ? b.latest.localeCompare(a.latest) : 0;
      return by || a.name.localeCompare(b.name);
    });
    const visible = sorted.filter(({ name, aliases }) => matches(`${name} ${aliases}`)).map(({ node }) => node);
    if (unknown.available && matches("Unknown sender")) visible.push(unknown);
    if (visible.length !== legend.children.length || visible.some((node, i) => node !== legend.children[i])) {
      const focus = document.activeElement;
      const kept = legend.contains(focus);
      legend.replaceChildren(...visible);
      if (kept) (legend.contains(focus) ? focus : find).focus({ preventScroll: true });
    }
    empty.hidden = Boolean(visible.length) || !text;
  }
  return { controls, legend, empty, update(points) {
    for (const row of rows.values()) Object.assign(row, { n: 0, latest: "" });
    unknown.available = false;
    for (const { t, station } of points) {
      const row = rows.get(station?.id);
      if (row) {
        row.n++;
        if (t > row.latest) row.latest = t;
      } else if (!station) unknown.available = true;
    }
    for (const { n, total } of rows.values()) total.textContent = `${n.toLocaleString("en-GB")} ${n === 1 ? "point" : "points"}`;
    arrange();
  } };
}
