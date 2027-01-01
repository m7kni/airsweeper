// A directory counts stored observations, not unique transmissions or time spent listening.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { askName } from "../core/editing.js";
import { count, mhz } from "../core/format.js";
import { anchor, button, field, note } from "../core/parts.js";
import { channelWho } from "../core/suggestions.js";
import { message, region } from "../core/states.js";
import { full } from "../core/time.js";

const PAGE = 40;
const ORDER = [["frequency", "Frequency"], ["events", "Most events"], ["airtime", "Most airtime"], ["first", "First heard"], ["last", "Last heard"]];
const RASTER = [["0", "Exact frequencies"], ["6250", "6.25 kHz raster"], ["12500", "12.5 kHz raster"]];
const hzLabel = (hz) => `${(hz / 1e6).toString()} MHz`;
const seconds = (n) => n == null ? "Not available" : `${n.toLocaleString(undefined, { maximumFractionDigits: 3 })} s`;
const bandKey = (band) => `${band.low_hz}:${band.high_hz}:${band.name}`;

function table(label, headers, rows) {
  return h("div", { class: "scroll card flush" }, h("table", { "aria-label": label },
    h("thead", {}, h("tr", {}, headers.map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, rows.map(([first, ...rest]) => h("tr", {}, h("th", { scope: "row" }, first),
      rest.map((value) => h("td", {}, value)))))));
}

function actions(row) {
  const { low_hz: low, high_hz: high, recording, key } = row;
  const freq = low === high ? low : `${low}..${high + 1}`;
  const protocol = row.types?.find((one) => one.type && one.kind !== "frame")?.type || row.types?.find((one) => one.type)?.type;
  return h("div", { class: "acts" },
    anchor("Search", link("search", { filters: { freq, routine: "yes" } }), { cls: "btn small" }),
    anchor("Calls", link("calls", { filters: { freq } }), { cls: "btn small" }),
    anchor("Sweep", link("sweep", { filters: { hz: low, hidden: "show" } }), { cls: "btn small" }),
    low > 0 && low <= 6_000_000_000 && anchor("Register", link("channels", { tab: "register", filters: { hz: low, ...(protocol && { type: protocol }) } }), { cls: "btn small" }),
    recording && key && anchor("Workbench", link("workbench", { filters: { recording, key } }), { cls: "btn small" }));
}

function directoryRows({ channels, activity_mhz: activity, loading }, bands) {
  const rows = channels.map((row) => {
    const mix = new Map();
    for (const { type, events } of row.types) mix.set(type, (mix.get(type) || 0) + events);
    const labels = [...new Set(bands.filter((band) => row.low_hz < band.high_hz && row.high_hz >= band.low_hz).map((band) => band.name))];
    const protocols = [...mix].sort((a, b) => b[1] - a[1]).map(([type, n]) => `${type || "Unclassified"}: ${count(n)}`);
    const range = row.low_hz !== row.high_hz && h("small", {}, ` (${hzLabel(row.low_hz)} to ${hzLabel(row.high_hz)})`);
    return [[hzLabel(row.freq_hz), range], labels.join(", ") || "No band label", protocols.join(", "), count(row.events),
      seconds(row.seconds), full(row.first), full(row.last), actions(row)];
  });
  return [loading && note("Recordings are still being read. The directory may be incomplete."),
    rows.length ? table("Frequency directory", ["Frequency", "Band", "Protocol mix", "Events", "Airtime", "First heard", "Last heard", "Open in"], rows)
      : message("empty", { title: "No active channels match" }),
    activity?.length && h("details", { class: "card" }, h("summary", {}, "Spectrum activity by MHz"),
      h("p", {}, "These totals cover each whole 1 MHz bucket shown above, including activity outside the channel filter. They are not channel durations."),
      table("Spectrum activity", ["MHz bucket", "Protocol", "Airtime"], activity.map(({ freq_mhz, type, seconds: total }) =>
        [`${freq_mhz} to ${freq_mhz + 1} MHz`, type || "Unclassified", seconds(total)])))];
}

function register(view, ctx) {
  const hz = Number(ctx.filters.hz?.[0]);
  view.append(...ctx.head("Check the local Ofcom register."), anchor("Channels", link("channels")));
  if (!Number.isSafeInteger(hz) || hz <= 0 || hz > 6_000_000_000) {
    view.append(note("Choose a channel up to 6 GHz."));
    return;
  }
  const type = ctx.filters.type?.[0];
  const who = type ? channelWho(type, hz) : null;
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    async load(signal) {
      const [reply, names] = await Promise.all([
        get("/register", { hz, ...(type && { type }) }, signal),
        who ? get("/edits/names", {}, signal).catch(() => ({ names: [] })) : { names: [] },
      ]);
      return { ...reply, current: names.names?.find((one) => one.id === who?.id)?.name ?? null };
    },
    show: ({ dated, possible_users: users, attribution, current }) => [h("h2", {}, `Register for ${mhz(hz)}`),
      note(dated ? `Register dated ${dated}. A licence does not identify a signal.` : "No register available."),
      users.length ? table("Possible users", ["Organisation", "Licence", "Frequency", "Name"], users.map((row) =>
        [row.name || "Not published", row.licence, mhz(row.hz),
          who && button("Use as name...", () => askName({ ...who, name: current }, row.name || ""), { cls: "link small" })])) : dated && h("p", {}, "No matching licences."),
      attribution && h("p", { class: "small quiet" }, attribution)],
  });
  view.append(part.node);
  part.reload();
}

function render(view, ctx) {
  if (ctx.tab === "register") { register(view, ctx); return; }
  const filters = Object.fromEntries(Object.entries(ctx.filters).map(([key, values]) => [key, values[0]]));
  const order = ctx.address.sort || "frequency", offset = Number(filters.offset) || 0;
  const here = (given, sort = order) => link("channels", { filters: given, sort });
  function controls(bands) {
    const band = [["", "All bands"], ...bands.map((one) => [bandKey(one), `${one.name} (${hzLabel(one.low_hz)} to ${hzLabel(one.high_hz)})`])];
    return h("form", { class: "card acts", "aria-label": "Channel filters", on: { submit(event) {
      event.preventDefault();
      const { order: sort, ...asked } = Object.fromEntries(new FormData(event.currentTarget));
      ctx.go(here(asked, sort));
    } } }, field("Band", { name: "band", value: filters.band, options: band }),
    field("From (Hz)", { name: "low", value: filters.low, type: "number", min: 0, step: 1 }),
    field("Below (Hz)", { name: "high", value: filters.high, type: "number", min: 1, step: 1 }),
    field("Group frequencies", { name: "raster", value: filters.raster || "0", options: RASTER }),
    field("Sort by", { name: "order", value: order, options: ORDER }),
    h("button", { class: "btn main" }, "Apply"), anchor("Clear", link("channels"), { cls: "btn link" }));
  }
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    async load(signal) {
      const { bands } = await get("/bands", { low: 0, high: 999_999_999_999_999 }, signal);
      const band = bands.find((one) => bandKey(one) === filters.band);
      const low = Math.max(Number(filters.low || 0), band?.low_hz ?? 0);
      const high = Math.min(Number(filters.high || 999_999_999_999_999), band?.high_hz ?? Infinity);
      if ((filters.band && !band) || low >= high || !Number.isSafeInteger(low) || !Number.isSafeInteger(high)) {
        return { bands, badRange: true };
      }
      const data = await get("/summary/channels", { low, high, limit: PAGE, offset, order,
        raster: filters.raster, directory: "yes" }, signal);
      return { bands, data };
    },
    show: ({ bands, data, badRange }) => [controls(bands), badRange ? message("empty", { title: "Choose an overlapping band and frequency range" })
      : directoryRows(data, bands), (offset > 0 || data?.more) && h("div", { class: "acts" },
      offset > 0 && anchor("Previous page", here({ ...filters, offset: Math.max(0, offset - PAGE) })),
      data?.more && anchor("Next page", here({ ...filters, offset: offset + PAGE })))],
  });
  view.append(...ctx.head("Frequency directory and spectrum activity from the search copy."), part.node);
  part.reload();
}

export default { title: "Channels", render };
