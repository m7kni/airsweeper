// A reception can name a device without supplying a measurement. Show both counts.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { line } from "../core/chart.js";
import { h } from "../core/dom.js";
import { count, mhz, seconds } from "../core/format.js";
import { anchor, badge, CHECKS, field } from "../core/parts.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { dateOf, full, moment, time, zoneLabel } from "../core/time.js";

const FILTERS = ["name", "unit", "device", "from", "to"];
const GAP = 6 * 3600e3;
const STATES = {
  encrypted: ["Encrypted", "lock"],
  not_decoded: ["Not decoded", "q"],
  missing: ["Reading missing", "gap"],
};
const units = (unit) => unit || "Unit unknown";
const number = new Intl.NumberFormat("en-GB", { maximumSignificantDigits: 12 });
const measured = (value, unit) => unit ? `${number.format(value)} ${unit}` : number.format(value);
const who = ({ name, scheme, value }) => [name, scheme, value].filter(Boolean).join(" · ");
const quantity = (n, noun) => `${count(n)} ${noun}${n === 1 ? "" : "s"}`;
const totals = ({ receptions, readings }) => `${quantity(receptions, "reception")}, ${quantity(readings, "reading")}`;
const use = (ctx, filters, item) => link("devices", { tab: ctx.tab, filters, item });
const source = (row) => ({ key: row.key, rec: row.recording });
const filterLabel = (key, value) => {
  const labels = { from: "From", to: "Until", unit: "Unit", name: "Reading", device: "Device" };
  try {
    if (key === "device") value = decodeURIComponent(value.split(":").at(-1));
    else if (key === "from" || key === "to") value = full(value);
  } catch {
    // If a link was typed incorrectly, the API will say which part it could not read.
  }
  return `${labels[key]}: ${value}`;
};
const words = (r) => r.reading_state === "measured"
  ? h("strong", {}, measured(r.value, r.unit))
  : badge(STATES[r.reading_state][0], { icon: STATES[r.reading_state][1] });

function controls(ctx, kind) {
  const one = (key) => ctx.filters[key] || "";
  const local = (value) => {
    try {
      return value ? `${dateOf(value)}T${time(value).slice(0, 8)}` : "";
    } catch {
      return ""; // leave an invalid address for the API to explain
    }
  };
  const submit = (event) => {
    event.preventDefault();
    const next = Object.fromEntries(new FormData(event.currentTarget));
    for (const key of ["from", "to"]) {
      if (next[key]) next[key] = next[key] === local(one(key)) ? one(key) : new Date(moment(next[key])).toISOString();
    }
    ctx.go(use(ctx, { ...next, device: one("device") }));
  };
  return h("form", { class: "controls card", role: "search", "aria-label": `Filter ${kind}`, on: { submit } },
    field("Reading name", { name: "name", value: one("name") }),
    field("Unit", { name: "unit", value: one("unit") }),
    ...[["from", "From"], ["to", "Until"]].map(([name, label]) =>
      field(`${label} (${zoneLabel()})`, { name, type: "datetime-local", step: "1", value: local(one(name)) })),
    h("button", { type: "submit", class: "btn main" }, "Filter readings"));
}

const reading = (row) => h("div", { class: "device-state" }, row.name, words(row), CHECKS[row.checked](),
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
  const both = same && (heard.name !== value.name || heard.unit !== value.unit || heard.checked !== value.checked);
  const others = row.names.filter((name) => name !== heard.name && name !== value?.name);
  const gap = interval_s > 0 ? `Mean gap ${seconds(interval_s)}` : "Interval unknown";
  return [
    h("dl", { class: "device-latest" }, same
      ? last(ctx, "Last heard and measured", value, both && heard)
      : [last(ctx, "Last heard", heard), last(ctx, "Last measured", value)]),
    others.length > 0 && h("p", {}, `Also measures ${others.join(", ")}`),
    h("p", { class: "quiet" }, `${mhz(freq_hz)} · ${gap}`),
    h("p", { class: "quiet" }, totals(row)),
  ];
}

function card(ctx, row) {
  return h("li", { class: "card device-summary" },
    h("h2", {}, h("a", { href: use(ctx, { ...ctx.filters, device: row.device.id }) }, who(row.device))),
    latest(ctx, row));
}

function series(ctx, { name, unit, readings, points }) {
  const label = `${name} (${units(unit)})`;
  return h("section", { class: "device-series" }, h("h3", {}, label),
    readings > points.length && h("p", { class: "quiet" }, `Showing the latest ${count(points.length)} of ${quantity(readings, "reading")}. Choose a shorter time to show the rest.`),
    line({ label, x: `Time (${zoneLabel()})`, y: label, gap: GAP, dots: points.length <= 4,
      points: points.map((p) => ({ x: Date.parse(p.t), y: p.value, breakBefore: p.break_before, href: use(ctx, ctx.filters, source(p)) })),
      showX: full, showY: (v) => measured(v, unit) }));
}

function detail(ctx, kind, data) {
  const [row] = data.devices;
  const name = who(row.device);
  const all = use(ctx, { ...ctx.filters, device: null });
  return [
    h("p", {}, anchor(`All ${kind}`, all, { cls: "link" })),
    h("section", { class: "card device-detail", "aria-label": name },
      h("div", { class: "acts spread" }, h("h2", {}, name),
        anchor("Open identity", link("identity", { filters: { id: row.device.id } }), { cls: "small" })),
      latest(ctx, row),
      data.series.length ? [data.series.map((one) => series(ctx, one)),
        h("p", { class: "quiet" }, "Up to four readings are shown as points. Lines break at gaps between source recordings or after more than six hours without a reading."),
        data.more_series && h("p", { class: "quiet" }, "More series are available. Filter by reading name or unit.")]
        : h("p", { class: "quiet" }, "There are no readable values for this device in the chosen range and units.")),
    h("h2", {}, "Recent receptions"),
    row.receptions > data.recent.length && h("p", { class: "quiet" }, `Showing the latest ${quantity(data.recent.length, "reception")}.`),
    table({ label: "Recent receptions", rows: data.recent, item: source, columns: [
      { label: `Time (${zoneLabel()})`, cell: (r) => full(r.t) },
      { label: "Reading", cell: words }, { label: "Name", cell: (r) => r.name || "Not known" },
      { label: "Unit", cell: (r) => units(r.unit) }, { label: "Check", cell: (r) => CHECKS[r.checked]() },
    ] }),
  ];
}

export default {
  title: "Messages and data",
  styles: true,
  render(view, ctx) {
    const tab = ctx.tab === "meters" ? "meters" : "sensors";
    const kind = tab;
    const filters = Object.fromEntries(FILTERS.filter((k) => ctx.filters[k]?.length).map((k) => [k, ctx.filters[k][0]]));
    const scoped = { ...ctx, tab, filters, address: { ...ctx.address, tab, filters: Object.fromEntries(Object.entries(filters).map(([k, v]) => [k, [v]])) } };
    const part = region(scoped, {
      label: filterLabel,
      load: (signal) => get("/devices", { ...filters, tab, after: ctx.filters.after?.[0] }, signal),
      show: (data) => data.devices.length
        ? (filters.device ? detail(scoped, kind, data) : [
          h("ul", { class: "cards device-cards" }, data.devices.map((row) => card(scoped, row))),
          data.next && h("p", { class: "center" }, anchor(`More ${kind}`, use(scoped, { ...filters, after: data.next }))),
        ])
        : message("empty", { title: `No ${kind} matched`, text: "Try a different time, reading name or unit." }),
    });
    view.append(...ctx.head(tab === "meters" ? "Meter receptions and readings" : "Sensor receptions and readings"), controls(scoped, kind), part.node);
    part.reload();
  },
};
