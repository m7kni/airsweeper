// A reception can name a device without supplying a measurement. Show both counts.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { line } from "../core/chart.js";
import { h, svg } from "../core/dom.js";
import { count, mhz, seconds } from "../core/format.js";
import { schemeName } from "../core/names.js";
import { anchor, badge, button, CHECKS, field, fieldErrors, protectionBadge } from "../core/parts.js";
import { openItem } from "../core/router.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { dateOf, full, moment, moments, time, zoneLabel } from "../core/time.js";
import { charts, compareDevices, downloadDevices, GAP } from "./devices/series.js";

const FILTERS = ["name", "unit", "from", "to"];
const DIRECTORY = ["q", "scheme", "freq", "stale", "low_battery", "checked"];
const SORTS = [["", "Last heard"], ["receptions", "Most receptions"], ["readings", "Most readings"],
  ["frequency", "Lowest frequency"], ["interval", "Shortest mean interval"], ["stale", "Stale first"]];
const CHECKS_FILTER = [["", "Any"], ["passed", "Passed"], ["failed", "Failed"], ["none", "No check"]];
const STATES = {
  encrypted: ["Encrypted", "lock"],
  not_decoded: ["Not decoded", "q"],
  missing: ["Reading missing", "gap"],
};
const units = (unit) => unit || "Unit unknown";
const number = new Intl.NumberFormat("en-GB", { maximumSignificantDigits: 12 });
const measured = (value, unit) => unit ? `${number.format(value)} ${unit}` : number.format(value);
const plain = (name, unit) => {
  if (!name) return "";
  const suffix = "_" + unit?.replace("°", "");
  return (unit && name.endsWith(suffix) ? name.slice(0, -suffix.length) : name).replaceAll("_", " ");
};
const who = ({ name, scheme, value }) => [name, schemeName(scheme), value].filter(Boolean).join(" · ");
const quantity = (n, noun) => `${count(n)} ${noun}${n === 1 ? "" : "s"}`;
const totals = ({ receptions, readings }) => `${quantity(receptions, "reception")}, ${quantity(readings, "reading")}`;
const use = (ctx, filters, item, sort = ctx.sort) => link("devices", { tab: ctx.tab, filters, item, sort });
const source = (row) => ({ key: row.key, rec: row.recording });
const filterLabel = (key, value) => {
  const labels = { from: "From", to: "Until", unit: "Unit", name: "Reading", device: "Device", protocol: "Protocol", freq_hz: "Channel",
    q: "Device ID or name", scheme: "Scheme", freq: "Frequency", stale: "Stale heartbeat", low_battery: "Low battery", checked: "Check" };
  try {
    if (key === "device") value = decodeURIComponent(value.split(":").at(-1));
    else if (key === "from" || key === "to") value = full(value);
    else if (key === "freq_hz" || key === "freq") value = mhz(Number(value));
    else if (key === "stale" || key === "low_battery") value = value === "true" ? "Yes" : "No";
    else if (key === "checked") value = CHECKS_FILTER.find(([k]) => k === value)?.[1] || value;
  } catch {
    // If a link was typed incorrectly, the API will say which part it could not read.
  }
  return `${labels[key]}: ${value}`;
};
const words = (r) => {
  const tier = protectionBadge(r.protection || (r.reading_state === "encrypted" ? "encrypted" : "clear"), {
    headerOnly: r.header_only, keySource: r.key_source,
  });
  if (r.reading_state === "measured") return [h("strong", {}, measured(r.value, r.unit)), tier];
  if (r.reading_state === "encrypted" && tier) return [tier];
  return [badge(STATES[r.reading_state][0], { icon: STATES[r.reading_state][1] }), tier];
};

function controls(ctx, kind, choices, directory) {
  const one = (key) => ctx.filters[key] || "";
  const local = (value) => {
    try {
      // datetime-local omits zero seconds. Match its spelling so an unchanged
      // input keeps the full precision of the linked reading interval.
      return value ? `${dateOf(value)}T${time(value).slice(0, 8).replace(/:00$/, "")}` : "";
    } catch {
      return ""; // leave an invalid address for the API to explain
    }
  };
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const errors = fieldErrors(problem);
  function apply(hours) {
    const { sort = ctx.sort, ...next } = Object.fromEntries(new FormData(form));
    if (hours) {
      if (!form.reportValidity()) return;
      next.from = new Date(Date.now() - hours * 3600000).toISOString();
      next.to = "";
    } else {
      for (const key of ["from", "to"]) {
        const text = next[key];
        if (!text) continue;
        const chosen = moments(text).at(key === "from" ? 0 : -1) ?? moment(text);
        next[key] = text === local(one(key)) ? one(key) : new Date(chosen).toISOString();
      }
    }
    if (Date.parse(next.from) >= Date.parse(next.to)) {
      errors.show("From must be before Until.", form.elements.to);
      form.elements.to.focus();
      return;
    }
    ctx.go(use(ctx, { ...ctx.filters, ...next }, null, sort));
  }
  const submit = (event) => { event.preventDefault(); apply(); };
  const bool = (label, name) => field(label, { name, value: one(name), options: [["", "Any"], ["true", "Yes"], ["false", "No"]] });
  const form = h("form", { class: "controls card", role: "search", "aria-label": `Filter ${kind}`, on: { submit, input: errors.edited } },
    directory && [
      field("Device ID or name", { name: "q", value: one("q") }),
      field("Protocol", { name: "protocol", value: one("protocol"), hint: "Exact protocol name" }),
      field("Identity scheme", { name: "scheme", value: one("scheme"), hint: "Exact scheme" }),
      field("Frequency (Hz)", { name: "freq", type: "number", step: "1", min: "0", value: one("freq"), hint: "Last reception" }),
      bool("Stale heartbeat", "stale"), bool("Low battery", "low_battery"),
      field("Last reception check", { name: "checked", value: one("checked"), options: CHECKS_FILTER }),
      field("Sort", { name: "sort", value: ctx.sort || "", options: SORTS }),
    ],
    field("Reading name", { name: "name", value: one("name"), list: choices.names.id }), choices.names,
    field("Unit", { name: "unit", value: one("unit"), list: choices.units.id }), choices.units,
    ...[["from", "From"], ["to", "Until"]].map(([name, label]) =>
      field(`${label} (${zoneLabel()})`, { name, type: "datetime-local", step: "1", value: local(one(name)) })),
    directory && h("div", { class: "acts", role: "group", "aria-label": "Time presets" },
      button("Last 24 hours", () => apply(24), { cls: "small" }),
      button("Last 7 days", () => apply(168), { cls: "small" })),
    h("button", { type: "submit", class: "btn main" }, "Filter readings"), problem);
  return form;
}

const reading = (row) => h("div", { class: "device-state" }, plain(row.name, row.unit), words(row), CHECKS[row.checked](),
  !row.unit && h("small", { class: "quiet" }, units(row.unit)));

function last(ctx, label, row, other) {
  return h("div", { class: "device-last" }, h("dt", {}, label),
    h("dd", {}, row ? [
      reading(row), other && reading(other),
      h("a", { href: use(ctx, ctx.filters, source(row)) }, full(row.t)),
    ] : h("span", { class: "quiet" }, "No matching reading")));
}

function latest(ctx, row) {
  const { last_heard: heard, last_measured: value, freq_hz, interval_s } = row;
  const same = value && heard.key === value.key && heard.recording === value.recording;
  const other = row.also_heard;
  const others = row.names.filter((name) => name !== heard.name && name !== value?.name && name !== other?.name);
  const gap = interval_s > 0 ? `Mean gap ${seconds(interval_s)}` : "Interval unknown";
  const age = (ctx.filters.to ? Date.parse(ctx.filters.to) : Date.now()) - Date.parse(heard.t);
  const badges = [row.battery_low && badge("Low battery", { tone: "bad" }),
    (row.stale ?? (interval_s > 0 && age > Math.max(3600e3, interval_s * 3000))) && badge("Stale heartbeat", { icon: "gap" }),
    row.receptions === 1 && badge("New in range")];
  return [
    badges.some(Boolean) && h("div", { class: "acts" }, badges),
    h("dl", { class: "device-latest" }, same
      ? last(ctx, "Last heard and measured", value, other)
      : [last(ctx, "Last heard", heard), last(ctx, "Last measured", value)]),
    !row.metrics && others.length > 0 && h("p", {}, `Also measures ${others.map((name) => plain(name)).join(", ")}`),
    h("p", { class: "quiet" }, `${mhz(freq_hz)} · ${gap}`),
    h("p", { class: "quiet" }, totals(row)),
  ];
}

function sparkline(points, label) {
  if (points.length < 2) return null;
  const values = points.map((point) => point.value);
  const low = Math.min(...values), high = Math.max(...values);
  const times = points.map((point) => Date.parse(point.t));
  const span = times.at(-1) - times[0];
  const marks = points.map((point, i) => {
    const broken = !i || point.break_before || times[i] - times[i - 1] > GAP;
    const x = span ? 2 + (times[i] - times[0]) * 96 / span : 50;
    const y = high === low ? 12 : 22 - (point.value - low) * 20 / (high - low);
    return `${broken ? "M" : "L"}${x} ${y}h0`;
  }).join("");
  return svg("svg", { viewBox: "0 0 100 24", class: "device-sparkline", role: "img",
    "aria-label": `${label} trend from ${points.length} recent readings` },
    svg("path", { d: marks, stroke: "currentColor", fill: "none", "stroke-width": 2, "stroke-linecap": "round" }));
}

function card(ctx, row) {
  return h("li", { class: "card device-summary" },
    h("h2", {}, h("a", { href: use(ctx, { ...ctx.filters, device: row.device.id }) }, who(row.device))),
    row.metrics?.length > 0 && h("ul", { class: "device-metrics", "aria-label": "Current readings" }, row.metrics.map((metric) => {
      const name = plain(metric.name, metric.unit);
      const label = name.charAt(0).toUpperCase() + name.slice(1);
      return h("li", {}, h("span", {}, label, " ", h("strong", {}, measured(metric.value, metric.unit))), sparkline(metric.points, label));
    })), latest(ctx, row));
}

function series(ctx, { name, unit, readings, points, buckets }) {
  const label = `${plain(name, unit)} (${units(unit)})`;
  const end = ctx.filters.to || buckets?.at(-1).until;
  const values = buckets ? buckets.map((b) => ({
    x: Date.parse(b.t), y: b.min, high: b.max,
    text: `${measured(b.min, unit)} to ${measured(b.max, unit)} · ${quantity(b.samples, "reading")}`,
    href: b.samples < readings && use(ctx, { ...ctx.filters, name, unit, from: b.t, to: b.until }),
  })) : points.map((p) => ({
    x: Date.parse(p.t), y: p.value, breakBefore: p.break_before, href: use(ctx, ctx.filters, source(p)),
    open(el) {
      el.dataset.key = p.key;
      el.focus({ preventScroll: true });
      openItem(source(p));
    },
  }));
  return h("section", { class: "device-series" }, h("h3", {}, label),
    buckets && h("p", { class: "quiet" }, `All ${quantity(readings, "reading")}. `, buckets.length === 1
      ? "These values share one time."
      : "Each mark spans the lowest to highest value. Select a mark or table entry to zoom in. Use Back to zoom out."),
    line({ label, x: `Time (${zoneLabel()})`, y: label, gap: GAP, dots: values.length <= 4,
      from: ctx.filters.from && Date.parse(ctx.filters.from), to: end && Date.parse(end),
      points: values, showX: full, showY: (v) => measured(v, unit) }));
}

function detail(ctx, kind, data) {
  const [row] = data.devices;
  const name = who(row.device);
  const { from, to, unit, name: selected } = ctx.filters;
  const all = use(ctx, { ...ctx.filters, device: null });
  return [
    h("p", {}, anchor(`All ${kind}`, all, { cls: "link" })),
    h("section", { class: "card device-detail", "aria-label": name },
      h("div", { class: "acts spread" }, h("h2", {}, name),
        anchor("Open identity", link("identity", { filters: { id: row.device.id, from, to, routine: "yes" } }), { cls: "small" })),
      latest(ctx, row),
      data.series.length ? [charts(data.series, kind === "meters", (one) => series(ctx, one)),
        h("p", { class: "quiet" }, "Series with up to four values are shown as dots. Lines break at gaps between source recordings or after more than six hours without a reading."),
        data.more_series && h("p", { class: "quiet" }, "More series are available. Filter by reading name or unit.")]
        : h("p", { class: "quiet" }, "There are no readable values for this device in the chosen range and units.")),
    h("h2", {}, "Recent receptions"),
    h("p", { class: "quiet" }, selected || unit
      ? "The table shows up to 25 recent receptions with matching readings. The reception total includes all reports in the period."
      : "The table shows up to 25 recent receptions. One reception may contain several readings."),
    table({ label: "Recent receptions", rows: data.recent, item: source, columns: [
      { label: `Time (${zoneLabel()})`, cell: (r) => full(r.t) },
      { label: "Reading", cell: words }, { label: "Name", cell: (r) => plain(r.name, r.unit) || "Not known" },
      { label: "Unit", cell: (r) => units(r.unit) }, { label: "Check", cell: (r) => CHECKS[r.checked]() },
    ] }),
  ];
}

const channel = ({ title, freq_hz }) => `${title} · ${mhz(freq_hz)}`;
const channelFilters = ({ protocol, freq_hz }) => ({ protocol, freq_hz });

function metricList(ctx, row) {
  return h("ul", {}, row.metrics.map(({ name, unit, readings, min, max }) => {
    const label = `${plain(name, unit)} (${units(unit)})`;
    const href = use(ctx, { ...ctx.filters, ...channelFilters(row), name, unit });
    const range = min === max ? measured(min, unit) : `${measured(min, unit)} to ${measured(max, unit)}`;
    return h("li", {}, anchor(label, href), `: ${range} · ${quantity(readings, "reading")}`);
  }));
}

function telemetry(ctx, data) {
  if (!data.channels.length) return message("empty", {
    title: "No telemetry matched", text: "Try a different time, reading name or unit.",
  });
  if (ctx.filters.protocol) {
    const [row] = data.channels;
    const all = use(ctx, { ...ctx.filters, protocol: null, freq_hz: null });
    return [h("p", {}, anchor("All channels", all, { cls: "link" })),
      h("section", { class: "card device-detail", "aria-label": channel(row) },
        h("h2", {}, channel(row)), metricList(ctx, row), charts(data.series, false, (one) => series(ctx, one)),
        data.more_series && h("p", { class: "quiet" }, "More series are available. Filter by reading name or unit."))];
  }
  return [h("ul", { class: "cards device-cards" }, data.channels.map((row) =>
    h("li", { class: "card device-summary" },
      h("h2", {}, anchor(channel(row), use(ctx, { ...ctx.filters, ...channelFilters(row) }))),
      h("p", { class: "quiet" }, `Latest reading: ${full(row.latest)}`),
      h("details", {}, h("summary", {}, quantity(row.metrics.length, "metric")), metricList(ctx, row))))),
    data.next && h("p", { class: "center" }, anchor("More channels", use(ctx, { ...ctx.filters, after: data.next })))];
}

export default {
  title: "Messages and data",
  styles: true,
  render(view, ctx) {
    const tab = ["meters", "telemetry"].includes(ctx.tab) ? ctx.tab : "sensors";
    const unattributed = tab === "telemetry";
    const kind = tab;
    const keys = [...FILTERS, "protocol", ...(unattributed ? ["freq_hz"] : ["device", ...DIRECTORY])];
    const filters = Object.fromEntries(keys.filter((k) => ctx.filters[k]?.length).map((k) => [k, ctx.filters[k][0]]));
    const directory = !unattributed && !filters.device;
    const sort = !unattributed && SORTS.some(([key]) => key === ctx.address.sort) ? ctx.address.sort : "";
    const after = ctx.filters.after?.[0];
    const profile = directory && (!after || after.startsWith("d1.")) ? "1" : undefined;
    const scoped = { ...ctx, tab, sort, filters, address: { ...ctx.address, tab, sort, filters: Object.fromEntries(Object.entries(filters).map(([k, v]) => [k, [v]])) } };
    const choices = { names: h("datalist", { id: "device-names" }), units: h("datalist", { id: "device-units" }) };
    const part = region(scoped, {
      label: filterLabel,
      removeTogether: unattributed ? [["protocol", "freq_hz"]] : [],
      load: (signal) => get("/devices", { ...filters, tab, after, sort, profile }, signal),
      show(data) {
        const readings = unattributed ? data.channels.flatMap((row) => row.metrics) : data.devices;
        for (const [key, list] of Object.entries(choices)) {
          const values = data.choices?.[key] ?? [...new Set(readings.flatMap((row) => unattributed ? row[key.slice(0, -1)] : row[key]).filter(Boolean))].sort();
          list.replaceChildren(...values.map((value) => h("option", { value })));
        }
        if (unattributed) return telemetry(scoped, data);
        return data.devices.length
        ? (filters.device ? detail(scoped, kind, data) : [
          data.choices && h("div", { class: "acts", role: "group", "aria-label": "Device page actions" },
            button("Download this page as CSV", () => downloadDevices(data.devices), { cls: "small" })),
          data.choices && compareDevices(data.devices, who, plain),
          h("ul", { class: "cards device-cards" }, data.devices.map((row) => card(scoped, row))),
          data.next && h("p", { class: "center" }, anchor(`More ${kind}`, use(scoped, { ...filters, after: data.next }))),
        ])
        : message("empty", { title: `No ${kind} matched`, text: "Try a different device, time or reading filter." });
      },
    });
    const heading = unattributed ? "Channel telemetry" : tab === "meters" ? "Meter receptions and readings" : "Sensor receptions and readings";
    const about = unattributed
      ? h("p", { class: "quiet" }, "Readings without a stored device identity, grouped by protocol and exact frequency.")
      : h("p", {}, anchor("Telemetry", link("devices", { tab: "telemetry", filters: { from: filters.from, to: filters.to } }), { cls: "link" }), " for readings without a stored device identity.");
    view.append(...ctx.head(heading), about, controls(scoped, kind, choices, directory), part.node);
    part.reload();
  },
};
