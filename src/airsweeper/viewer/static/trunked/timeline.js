import { h, styles } from "../core/dom.js";
import { mhz, seconds } from "../core/format.js";
import { table } from "../core/rows.js";
import { tableExport } from "../core/table_export.js";
import { full, zone, zoneLabel } from "../core/time.js";

const title = "Channel and timeslot timeline";
const ticks = [0, 25, 50, 75, 100];
const elapsed = new Intl.NumberFormat("en-GB", { maximumFractionDigits: 5 });
const utc = (ms) => new Date(ms).toISOString();
const stamp = (ms) => zone() === "UTC"
  ? utc(ms).replace("T", " ").replace(/(?:\.000)?Z$/, " UTC") : full(ms, undefined, true);
const clock = (ms) => h("time", { datetime: utc(ms) }, stamp(ms));
const laneName = ({ freq_hz, slot }) => `${mhz(freq_hz)} · ${slot ? `Slot ${slot}` : "Slot not reported"}`;
const type = ({ activity }) => activity === "call" ? "Call" : "Grant";
const caption = (event) => `${type(event)}${event.label ? `: ${event.label}` : ""}`;
const duration = ({ activity, seconds: length }) => activity === "grant" ? "Instant" : seconds(length);
const action = ({ activity }) => activity === "grant" ? "Open linked call" : "Open call";

function normalise(event) {
  const { activity, freq_hz, href, slot } = event;
  if ((activity !== "call" && activity !== "grant") || !Number.isSafeInteger(freq_hz) || freq_hz <= 0) return [];
  const start = Date.parse(event.t);
  if (!Number.isFinite(start)) return [];
  const length = activity === "call" && Number.isFinite(event.seconds) && event.seconds > 0 ? event.seconds : null;
  return [{ ...event, start, end: start + (length ?? 0) * 1000, seconds: length,
    slot: /^[1-9]\d*$/.test(slot) && Number.isSafeInteger(Number(slot)) ? Number(slot) : null,
    href: typeof href === "string" && href.startsWith("#/") ? href : null }];
}

function lanes(events, span) {
  const groups = new Map();
  for (const event of events) {
    const key = `${event.freq_hz}:${event.slot}`;
    if (!groups.has(key)) groups.set(key, { freq_hz: event.freq_hz, slot: event.slot, tracks: [] });
    const tracks = groups.get(key).tracks;
    let index = tracks.findIndex(({ until }) => until <= event.start);
    if (index < 0) index = tracks.push({ events: [] }) - 1;
    tracks[index].events.push(event);
    // A point still occupies space. Stagger nearby points rather than bury their links.
    tracks[index].until = Math.max(event.end, event.start + span / 40);
  }
  return [...groups.values()].sort((a, b) => a.freq_hz - b.freq_hz || (a.slot ?? Infinity) - (b.slot ?? Infinity));
}

function mark(event, start, span) {
  const point = event.end === event.start;
  const text = `${caption(event)} · ${laneName(event)} · ${stamp(event.start)} · ${duration(event)}`;
  return h(event.href ? "a" : "span", {
    class: `timeline-mark ${event.activity}${point ? " timeline-point" : ""}`,
    href: event.href,
    title: text,
    "aria-label": event.href && `${text} · ${action(event)}`,
    style: { "--at": `${100 * (event.start - start) / span}%`, "--length": `${100 * (event.end - event.start) / span}%` },
  }, point ? h("span", { class: "sr" }, text) : h("span", {}, caption(event)));
}

function list(events) {
  const rows = events.map((event) => ({ start: utc(event.start), freq_hz: event.freq_hz,
    slot: event.slot, activity: type(event), seconds: event.seconds }));
  return h("details", {}, h("summary", {}, "Timeline as a table"),
    tableExport("trunked-timeline-events", rows, {
      label: "Export timeline events", scope: "Only plotted events, in table order, with UTC start times and without identities",
    }), table({
      label: "Timeline events", rows: events, columns: [
        { label: `Start (${zoneLabel()})`, cell: (event) => clock(event.start) },
        { label: "Channel and slot", cell: laneName },
        { label: "Activity", cell: caption },
        { label: "Length", cell: duration },
        { label: "Call", cell: (event) => event.href ? h("a", {
          href: event.href, "aria-label": `${action(event)}: ${caption(event)} · ${stamp(event.start)}`,
        }, action(event)) : event.activity === "grant" ? "Not linked" : "Unavailable" },
      ],
    }));
}

/** Render supplied call intervals and grant instants. The caller supplies t (ISO with zone),
 * freq_hz and slot (the traffic channel for grants), activity (call or grant), optional seconds
 * and label, and a viewer hash href for the call or matched grant. This view never matches grants
 * by proximity, opens media, or fetches additional events. */
export async function trunkedTimeline(events) {
  const rows = events.flatMap(normalise).sort((a, b) => a.start - b.start || a.end - b.end);
  const heading = h("h2", {}, title);
  if (!rows.length) return h("section", { class: "card", "aria-label": title }, heading, h("p", {}, "No calls or grants with a known channel and time."));
  await styles("trunked/timeline.css");
  const start = rows[0].start;
  const span = (rows.reduce((end, row) => Math.max(end, row.end), start) - start) || 1000;
  const axis = h("div", { class: "timeline-lane timeline-scale", "aria-hidden": "true" }, h("b", {}, "Channel · Slot"),
    h("div", { class: "timeline-axis" }, ticks.map((value) => h("span", { style: { "--at": `${value}%` } },
      `${elapsed.format(span * value / 100 / 1000)} s`))));
  const channels = lanes(rows, span).map((lane) => {
    const name = laneName(lane);
    const tracks = lane.tracks.map(({ events }) => h("div", { class: "timeline-track" },
      events.map((event) => mark(event, start, span))));
    return h("div", { class: "timeline-lane", role: "group", "aria-label": name }, h("b", {}, name), h("div", {}, tracks));
  });
  return h("section", { class: "card trunked-timeline", "aria-label": title }, heading,
    h("p", { class: "quiet" }, "Seconds from ", clock(start), ". Calls with a known length are bars. Grants and calls without a length are points."),
    list(rows),
    h("div", { class: "timeline-scroll", role: "region", "aria-label": "Timeline chart", tabindex: "0" },
      h("div", { class: "timeline-chart" }, axis, channels)));
}
