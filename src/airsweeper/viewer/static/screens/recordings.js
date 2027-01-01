// What was recorded, what was read from it and what is missing. Home uses the words and links too.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { count, hz, mhz, seconds } from "../core/format.js";
import { anchor, badge, button, facts, field, fieldErrors, note, tabs } from "../core/parts.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { ago, date, dateOf, full, moment, moments as times, time, zoneLabel } from "../core/time.js";
import { possibleMatches } from "../core/possible_matches.js";
import { groupingDiagnostics } from "./recordings/grouping-diagnostics.js";
import { operations } from "./recordings/operations.js";
import { orderedTable } from "./recordings/ordered_table.js";

const HOUR = 3600e3;
const RECORDING = {
  __proto__: null, // every state comes from the server
  heard: ["Items found", "check", "good"],
  silent: ["Searched, nothing found", "check"],
  unknown: ["Nothing found, search unknown", "q"],
  failed: ["Decoder failed", "warn", "bad"],
  import_failed: ["Import failed", "warn", "bad"],
  waiting: ["Waiting for import", "clock"],
  media_missing: ["Audio file missing", "warn", "bad"],
};
const GAP = {
  __proto__: null,
  not_recorded: ["Not recorded", "warn", "bad"],
  not_loaded: ["Planned, not loaded yet", "clock"],
  idle: ["Receiver idle", "check"],
  unknown: ["No recording, schedule unknown", "gap"],
};
const JOB = {
  __proto__: null,
  failed: ["Failed", "warn", "bad"],
  import_failed: ["Import failed", "warn", "bad"],
  stalled: ["Stalled", "warn", "bad"],
  running: ["Running", "clock"],
  waiting: ["Waiting for import", "clock"],
  queued: ["Queued", "clock"],
  done: ["Done", "check", "good"],
};
const PART = {
  __proto__: null,
  ready: ["Available", "check", "good"],
  available: ["Available", "check", "good"],
  unavailable: ["Not available", "warn", "bad"],
  storage_offline: ["Not answering", "warn", "bad"],
  storage_missing: ["Not connected", "warn", "bad"],
  storage_busy: ["Busy", "clock"],
  off: ["Off", "live"],
  not_set: ["Not set up", "live"],
};
const ERRORS = {
  __proto__: null,
  MemoryKill: "A decoder needed more memory than there was.",
  WorkerExit: "The decoder program stopped again and again.",
};
const FOLDERS = { __proto__: null, audio: "Audio", older_audio: "Older audio", copies: "Cleaned copies" };

const show = (words, state) => {
  const [label, icon, tone] = words[state] || [state, "q"];
  return badge(label, { icon, tone });
};
export const recordingState = (state) => show(RECORDING, state);
export const gapState = (state) => show(GAP, state);
export const jobState = (state) => show(JOB, state);
export const isProblem = (state) => ["failed", "import_failed", "waiting"].includes(state);

export const recordingLink = (uid) => link("recordings", { filters: { recording: uid } });
export const recordings = (n) => `${count(n)} ${n === 1 ? "recording" : "recordings"}`;
export const LOADING = "Older recordings are still being loaded. Counts can grow, and a gap can still fill.";

/** "3 min 20 s", or "2 h 5 min" for something long. */
export function length(s) {
  if (s === null || s === undefined || s < 3600) return seconds(s);
  const minutes = Math.round(s / 60);
  return `${Math.floor(minutes / 60)} h ${minutes % 60} min`;
}
const between = (a, b) => length((Date.parse(b) - Date.parse(a)) / 1000);
export const moments = (a, b) => `${date(a)}, ${time(a)} to ${dateOf(a) === dateOf(b) ? "" : `${date(b)}, `}${time(b)}`;
const band = ({ low_hz: low, high_hz: high }) => (low === null ? "Not known" : `${mhz(low)} to ${mhz(high)}`);
const radio = (name) => name === "import" ? "Imported recording" : name || "Unknown";

/** Whether saved data, each folder of files and live radio can be reached, each with its own time. */
export const parts = (ctx) =>
  region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: async (signal) => {
      const [health, live] = await Promise.all([get("/health", {}, signal), get("/recordings/live", {}, signal)]);
      const files = Object.entries(health.files).map(([name, one]) => [FOLDERS[name] || name, one]);
      return [["Saved data", health.database], ...files, ["Live radio", live.live]];
    },
    show: (list) => h("ul", { class: "plain" }, list.map(([name, { state, checked }]) =>
      h("li", {}, h("span", {}, name), show(PART, state), h("small", { class: "quiet" }, `Checked ${time(checked)}`)))),
  });

/* ---------- Timeline ---------- */

const share = (t, from, to) => `${Math.max(0, Math.min(100, ((Date.parse(t) - from) / (to - from)) * 100))}%`;

function mark(cls, a, b, [from, to], tip, href) {
  const left = share(a, from, to);
  const style = { left, width: `calc(${share(b, from, to)} - ${left})` };
  // The same links are in the list below, so the Tab key need not pass hundreds of bars.
  return h(href ? "a" : "span", { class: cls, style, href, tabindex: href && "-1", "data-tip": tip, "aria-hidden": href ? undefined : "true", "aria-label": href && tip });
}

/** Recordings that overlap go on lines of their own. */
function lines(recordings) {
  const out = [];
  for (const one of recordings) {
    const start = Date.parse(one.start);
    const free = out.find((line) => line.end <= start);
    const line = free || { list: [] };
    if (!free) out.push(line);
    line.list.push(one);
    line.end = Date.parse(one.end || one.start);
  }
  return out.map((line) => line.list);
}

const KEY = [
  ["tl-rec heard", "Items found"], ["tl-rec silent", "Nothing found"], ["tl-rec bad", "Decoder or import failed"], ["tl-rec waiting", "Waiting for import"],
  ["tl-gap not_recorded", GAP.not_recorded[0]], ["tl-gap not_loaded", GAP.not_loaded[0]], ["tl-gap idle", GAP.idle[0]], ["tl-gap unknown", GAP.unknown[0]],
  ["tl-over", "Overlap"],
];

/** "said" is true when the list says that no schedule is known. Then the gaps need not repeat it. */
function drawTimeline(data, said) {
  const plain = said && !data.recordings.some(({ plan }) => plan.state !== "unknown")
    && !data.receivers.some(({ gaps }) => gaps.some(({ state }) => state !== "unknown"));
  const word = (state) => (plain ? "No recording" : (GAP[state] || [state])[0]);
  const span = [Date.parse(data.from), Date.parse(data.to)];
  const look = ({ states }) => (states.includes("failed") || states.includes("import_failed") ? "bad"
    : ["waiting", "heard"].find((state) => states.includes(state)) || "silent");
  const recording = (one) => {
    const words = one.states.map((state) => (RECORDING[state] || [state])[0]).join(", ");
    const centre = one.centre_hz === null ? "Centre unknown" : `Centre ${mhz(one.centre_hz)}`;
    const tip = `${full(one.start)}\n${centre}, ${length(one.seconds)}, ${words}`;
    return mark(`tl-rec ${look(one)}`, one.start, one.end || one.start, span, tip, recordingLink(one.recording));
  };
  const gap = (one) => mark(`tl-gap ${one.state}`, one.start, one.end, span, `${word(one.state)}\n${moments(one.start, one.end)}`);
  const lanes = data.receivers.map(({ receiver, gaps }) => {
    const own = lines(data.recordings.filter((one) => one.receiver === receiver));
    if (!own.length) own.push([]);
    return h("div", { class: "tl-row" }, h("span", { class: "tl-name" }, radio(receiver)),
      h("div", {}, own.map((line, i) => h("div", { class: "tl-track" }, i === 0 && gaps.map(gap), line.map(recording)))));
  });
  if (data.overlaps.length) {
    lanes.push(h("div", { class: "tl-row" }, h("span", { class: "tl-name" }, "Overlaps"),
      h("div", {}, h("div", { class: "tl-track" }, data.overlaps.map((one) =>
        mark("tl-over", one.start, one.end, span, `More than one recording\n${moments(one.start, one.end)}`))))));
  }
  const all = [...data.recordings.map((one) => `tl-rec ${look(one)}`),
    ...data.receivers.flatMap(({ gaps }) => gaps.map((one) => `tl-gap ${one.state}`)), ...data.overlaps.map(() => "tl-over")];
  const key = h("div", { class: "tl-key" }, KEY.filter(([cls]) => all.includes(cls)).map(([cls, words]) =>
    h("span", {}, h("i", { class: cls, "aria-hidden": "true" }), cls === "tl-gap unknown" ? word("unknown") : words)));
  const middle = new Date((span[0] + span[1]) / 2);
  const axis = h("div", { class: "tl-row" }, h("span"), h("div", { class: "xax ends tl-axis" },
    [data.from, middle, data.to].map((t) => h("span", {}, `${date(t)}, ${time(t).slice(0, 5)}`))));
  const list = [
    ...data.receivers.flatMap(({ receiver, gaps }) => gaps.map((one) => ({ ...one, receiver }))),
    ...data.overlaps.map((one) => ({ ...one, overlap: true })),
  ].sort((a, b) => Date.parse(a.start) - Date.parse(b.start));
  return [
    h("div", { class: "timeline", role: "group", "aria-label": "Timeline of recordings" }, lanes, axis), key,
    data.more && note("There are more recordings than one timeline can hold. Choose a shorter time."),
    h("details", { class: "tbl" }, h("summary", {}, `Show ${count(list.length)} ${data.filtered ? "overlaps" : "gaps and overlaps"} as a table`),
      table({ label: "Gaps and overlaps", rows: list, columns: [
        { label: "What", cell: (r) => (r.overlap ? badge("Overlap") : plain ? badge(word(r.state), { icon: "gap" }) : gapState(r.state)) },
        { label: "Receiver", cell: (r) => (r.overlap ? "" : radio(r.receiver)) },
        { label: "Time", cell: (r) => moments(r.start, r.end) },
        { label: "Length", num: true, cell: (r) => between(r.start, r.end) },
        !plain && { label: "Planned band", cell: (r) => (r.plan ? band(r.plan) : "") },
      ].filter(Boolean) })),
  ];
}

function timeline(ctx, first, last, said) {
  if (ctx.filters.state?.[0] === "media_missing") return note("Missing audio is checked a page at a time in the list. No timeline is available for this filter.");
  const span = 8 * 24 * HOUR;
  let end = last;
  const move = (until) => { end = until; part.reload(); };
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: (signal) => get("/recordings/timeline", {
      ...ctx.filters, limit: null, after: null,
      from: new Date(Math.max(first, end - span)).toISOString(), to: new Date(end).toISOString(),
    }, signal),
    show: (data) => h("div", {},
      last - first > span && h("div", { class: "acts" },
        button("Earlier timeline", () => move(Date.parse(data.from)), { disabled: Date.parse(data.from) <= first }),
        moments(data.from, data.to),
        button("Later timeline", () => move(Date.parse(data.to) + span), { disabled: Date.parse(data.to) >= last })),
      data.filtered && note("Only matching recordings are shown. Clear the recording filters to see gaps."),
      data.receivers.length ? drawTimeline(data, said)
        : h("p", { class: "quiet" }, data.filtered ? "No recording matched in this window." : "Nothing was recorded near this time, and the schedule is unknown.")),
  });
  part.reload();
  return h("section", { class: "card" }, h("h2", {}, "Timeline"), part.node);
}

/* ---------- The list ---------- */

const minutes = (s) => `${Number(s) / 60} min`;
const LABELS = {
  __proto__: null,
  from: (v) => `From ${full(v)}`,
  to: (v) => `To ${full(v)}`,
  min_seconds: (v) => `At least ${minutes(v)}`,
  max_seconds: (v) => `At most ${minutes(v)}`,
  low: (v) => `Centre from ${mhz(v)}`,
  high: (v) => `Centre to ${mhz(v)}`,
  rate: (v) => `Rate ${hz(Number(v))}`,
  receiver: (v) => `Receiver ${radio(v)}`,
  state: (v) => (RECORDING[v] || JOB[v] || [v])[0],
};
const label = (name, value) => {
  try {
    return LABELS[name] ? LABELS[name](value) : `${name}: ${value}`;
  } catch {
    return `${name}: ${value}`; // a time that cannot be read. The server says so
  }
};

const local = (t) => {
  try {
    return `${dateOf(t)}T${time(t).slice(0, 5)}`;
  } catch {
    return "";
  }
};

function form(ctx, choices) {
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const errors = fieldErrors(problem);
  const now = (name) => ctx.filters[name]?.[0] || "";
  const part = (name, by) => (now(name) ? Number(now(name)) / by : "");
  const any = (list, words = String) => [["", "Any"], ...list.map((v) => [v, words(v)])];
  const search = (event) => {
    event.preventDefault();
    errors.clear();
    const given = Object.fromEntries(new FormData(event.target));
    const whole = (text, by) => (text === "" ? "" : Math.round(Number(text) * by));
    const at = (name) => {
      const text = given[name];
      if (!text) return "";
      if (now(name) && text === local(now(name))) return now(name);
      return new Date(times(text).at(name === "from" ? 0 : -1) ?? moment(text)).toISOString();
    };
    const from = at("from"), to = at("to");
    const invalid = (from, to, words) => {
      const { elements } = event.target;
      errors.show(words, elements[from], elements[to]);
      elements[to].focus();
    };
    if (Date.parse(from) >= Date.parse(to)) return invalid("from", "to", "The start must be before the end.");
    if (given.max && +given.min > +given.max) return invalid("min", "max", "The minimum length cannot exceed the maximum.");
    if (given.high && +given.low > +given.high) return invalid("low", "high", "The first centre frequency cannot exceed the last.");
    ctx.go(link("recordings", { filters: {
      from, to, min_seconds: whole(given.min, 60), max_seconds: whole(given.max, 60),
      low: whole(given.low, 1e6), high: whole(given.high, 1e6),
      receiver: given.receiver, rate: given.rate, stage: given.stage, state: given.state,
    } }));
  };
  const number = { type: "number", min: "0", step: "any" };
  return h("form", { class: "controls card", role: "search", "aria-label": "Recordings", on: { submit: search, input: errors.edited } },
    field(`From (${zoneLabel()})`, { name: "from", type: "datetime-local", value: now("from") && local(now("from")) }),
    field(`To (${zoneLabel()})`, { name: "to", type: "datetime-local", value: now("to") && local(now("to")) }),
    field("At least, minutes", { name: "min", ...number, value: part("min_seconds", 60) }),
    field("At most, minutes", { name: "max", ...number, value: part("max_seconds", 60) }),
    field("Centre from, MHz", { name: "low", ...number, value: part("low", 1e6) }),
    field("Centre to, MHz", { name: "high", ...number, value: part("high", 1e6) }),
    field("Receiver", { name: "receiver", options: any(choices.receivers, radio), value: now("receiver") }),
    field("Sample rate", { name: "rate", options: any(choices.rates, hz), value: now("rate") }),
    choices.stages.some(Boolean) && field("Stage", { name: "stage", options: any(choices.stages.filter(Boolean)), value: now("stage") }),
    field("State", { name: "state", options: any(choices.states, (s) => (RECORDING[s] || [s])[0]), value: now("state") }),
    h("button", { type: "submit", class: "btn main" }, "Search"), problem);
}

const scheduled = (rows) => rows.some(({ plan }) => plan.state !== "unknown");
const planned = ({ state, start, end }) =>
  (state === "planned" ? moments(start, end) : state === "not_planned" ? "Nothing planned" : "Schedule unknown");

/** Keep earlier rows and any open details in place when another page arrives. */
function paged(ctx, first, { label, columns, added, presets }) {
  const grid = orderedTable(label, columns);
  const problem = h("div", { role: "alert", class: "problem", tabindex: "-1" });
  const notice = h("p", { class: "quiet small", role: "status" });
  const jobs = Boolean(first.jobs);
  let filter = 0;
  const tools = (presets || []).map(([text, match], i) => button(text, () => {
    tools[filter].setAttribute("aria-pressed", "false");
    filter = i;
    tools[filter].setAttribute("aria-pressed", "true");
    grid.filter(match);
    report();
  }, { cls: "small pill", pressed: i === 0 }));
  const report = () => {
    notice.textContent = !filter || grid.count ? "" : after
      ? "No loaded recordings match. Show more to check the next page."
      : "No loaded recordings match this filter.";
  };
  const seen = new Set();
  let after;
  const more = button("Show more", async () => {
    problem.textContent = "";
    more.disabled = true;
    try {
      const page = await get(jobs ? "/recordings/jobs" : "/recordings", { ...ctx.filters, after, coverage: jobs ? null : 1 }, ctx.signal);
      more.disabled = false;
      const row = add(page);
      if (!row && !after && !filter) problem.textContent = "There are no more matches.";
      (row?.querySelector("a, summary") || (after ? more : filter ? tools[filter] : problem)).focus();
    } catch (error) {
      if (ctx.signal.aborted) return;
      problem.textContent = error.message;
      more.disabled = false;
      more.focus();
    }
  });
  function add(page) {
    after = page.after;
    more.hidden = !after;
    // A job may have changed state and moved later in the queue.
    const rows = (page.jobs || page.recordings).filter((r) => !seen.has(r.job || r.recording));
    for (const r of rows) seen.add(r.job || r.recording);
    added?.(page, rows, grid);
    const row = grid.add(rows);
    report();
    return row;
  }
  add(first);
  return [
    h("p", { class: "quiet small" }, jobs
      ? "Column sorting applies to loaded jobs. Show more loads the next page in queue order."
      : "Sort and filter loaded recordings below. Show more loads the next page in newest-first order. The timeline uses the search filters above."),
    tools.length > 0 && h("div", { class: "acts pills", role: "group", "aria-label": "Filter loaded recordings" }, tools),
    notice, grid.node, h("div", { class: "center" }, more, problem),
  ];
}

function listed(ctx, first) {
  const cells = new Map();
  const trouble = h("div");
  const schedule = h("p", { class: "quiet" }, "Schedule unknown for these recordings, so it is not known what was planned.");
  const unchecked = h("div");

  /** Rows come first. The files can be slow, so their state is added when it is known. */
  async function files(list) {
    const uids = list.filter((r) => !r.states.includes("media_missing")).map((r) => r.recording);
    if (!uids.length) return;
    try {
      const { media } = await get("/recordings/media", { recording: uids }, ctx.signal);
      const states = Object.entries(media);
      for (const [uid, { state }] of states) {
        if (state === "media_missing") cells.get(uid).append(recordingState(state));
      }
      const unsure = states.filter(([, { state }]) => !["none", "available", "media_missing"].includes(state)).length;
      if (unsure) trouble.replaceChildren(note(`The audio files of ${recordings(unsure)} could not be checked, because their storage cannot be used now.`));
    } catch (error) {
      if (!ctx.signal.aborted) trouble.replaceChildren(note("The audio files could not be checked. ", error.message));
    }
  }

  function state(r) {
    const cell = h("span", { class: "states" }, r.states.map(recordingState));
    cells.set(r.recording, cell);
    return cell;
  }
  const columns = [
    { label: "Start", order: (r) => Date.parse(r.start), cell: (r) => h("a", { href: recordingLink(r.recording) }, full(r.start)) },
    { label: "Length", order: (r) => r.seconds, num: true, cell: (r) => length(r.seconds) },
    { label: "Receiver", order: (r) => r.receiver ? radio(r.receiver) : null, cell: (r) => radio(r.receiver) },
    { label: "Centre", order: (r) => r.centre_hz, num: true, cell: (r) => (r.centre_hz === null ? "Unknown" : mhz(r.centre_hz)) },
    { label: "Rate", order: (r) => r.rate, num: true, cell: (r) => (r.rate === null ? "Unknown" : hz(r.rate)) },
    { label: "State", order: (r) => r.states.map((s) => (RECORDING[s] || [s])[0]).join(", "), cell: state },
    { label: "Rows copied", order: (r) => r.rows, num: true, cell: (r) => count(r.rows) },
    { label: "Media coverage", cls: "txt", cell: (r) => mediaCoverage(r.coverage) },
    { label: "Workbench", cell: (r) => anchor("Open in Workbench", link("workbench", { filters: { recording: r.recording } }), {
      cls: "btn small", aria: `Open in Workbench: ${full(r.start)}, ${radio(r.receiver)}`,
    }) },
  ];
  const presets = [
    ["All loaded recordings", () => true],
    ["Has spectrum", (r) => r.coverage?.spectrum?.state === "available"],
    ["Has failures", (r) => r.states.some((s) => s === "failed" || s === "import_failed")],
  ];
  let staged = false, total = 0;
  function added(page, rows, grid) {
    total += page.unchecked;
    if (total) unchecked.replaceChildren(note(`The files of ${recordings(total)} could not be checked, so this list may be too short.`));
    // Only add an optional column on the first page that has a value for it.
    if (!staged && rows.some((r) => r.stage)) {
      staged = true;
      grid.column({ label: "Stage", order: (r) => r.stage || null, cell: (r) => r.stage || "" });
    }
    if (!schedule.hidden && scheduled(rows)) {
      schedule.hidden = true;
      grid.column({ label: "Planned", order: (r) => r.plan.start ? Date.parse(r.plan.start) : null, cell: (r) => planned(r.plan) });
    }
    files(rows);
  }
  return [trouble, unchecked, schedule, paged(ctx, first, { label: "Recordings", columns, added, presets })];
}

function list(view, ctx) {
  const plain = { ...ctx, address: { ...ctx.address, filters: {} } };
  const search = region(plain, { load: (signal) => get("/recordings/choices", {}, signal), show: (choices) => form(ctx, choices) });
  const results = region(ctx, {
    label,
    load: (signal) => get("/recordings", { ...ctx.filters, coverage: 1 }, signal),
    show: (page) => {
      const newest = page.recordings[0];
      const [from, to] = [ctx.filters.from?.[0], ctx.filters.to?.[0]];
      const end = to ? Date.parse(to) : from ? Date.parse(from) + 24 * HOUR : Date.parse(newest?.end || newest?.start);
      const start = from ? Date.parse(from) : end - 24 * HOUR;
      return h("div", {},
        page.loading && note(LOADING),
        start < end && timeline(ctx, start, end, newest && !scheduled(page.recordings)),
        newest || page.after ? listed(ctx, page)
          : message("empty", { title: "No recording matched", text: page.unchecked ? "The storage of some recordings cannot be used now, so their files could not be checked." : "Remove a filter, or choose another time." }));
    },
  });
  view.append(search.node, results.node, clipHealth(ctx));
  search.reload();
  results.reload();
}

/* ---------- One recording ---------- */

const clock = (s) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const spans = (list) => list.map(([a, b]) => `${clock(a)} to ${clock(b)}`).join(", ");
const problemOf = (code) => ERRORS[code] || "It stopped with an error.";
const measured = (value) => value == null ? "Not known" : count(value);
const totals = [
  ...[["Passed", "passed"], ["Failed", "failed"], ["Checked words", "checked_words"],
    ["Frames", "frames"], ["Skipped minutes", "skipped_minutes"]].map(([label, key]) => ({
    label, num: true, cell: (d) => measured(d[key]),
  })),
  { label: "Peak", num: true, cell: (d) => d.peak_db == null ? "Not known" : `${d.peak_db.toFixed(1)} dB` },
];
const decoder = { label: "Decoder", cell: (d) => `${d.title} (${d.version})` };
const foundAt = (d) => d.found == null ? "Not known" : d.found.length ? spans(d.found) : "None";
const SKIPS = { __proto__: null, weak: "Weak", busy: "Busy", band: "Excluded band", format: "Excluded format",
  excluded: "Excluded", encrypted: "Encrypted", other: "Other" };

function mediaCoverage(coverage) {
  if (!coverage) return "Media catalogue not known";
  const { clips, spectrum } = coverage;
  const storage = (one) => `${count(one.bytes)} B catalogued · ${one.published ? "Published" : "Not published"}`;
  const skipped = clips && Object.entries(clips.skipped).sort(([a], [b]) => a.localeCompare(b));
  return h("ul", { class: "plain" },
    h("li", {}, spectrum ? `Spectrum: ${spectrum.state || "unknown"} · ${storage(spectrum)}` : "Spectrum: not catalogued"),
    h("li", {}, clips ? `Clips: ${count(clips.available)} of ${count(clips.count)} available · ${storage(clips)}` : "Clips: not catalogued"),
    skipped?.length > 0 && h("li", {}, `Skipped: ${skipped.map(([why, n]) => `${SKIPS[why] || "Other"} ${count(n)}`).join(", ")}`));
}

function clipHealth(ctx) {
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: (signal) => get("/health", {}, signal),
    show: ({ clips }) => clips?.state === "available" ? facts([
      ["Finished media sets", measured(clips.spectrums)], ["Clips", measured(clips.clips)],
      ["Missing sets", measured(clips.sets_missing)], ["Changed sets", measured(clips.sets_changed)],
      ["Refused sets", measured(clips.sets_refused)], ["Missing clips", measured(clips.clips_missing)],
      ["Changed clips", measured(clips.clips_changed)], ["Damaged spectra", measured(clips.spectrums_damaged)],
    ]) : note(clips?.state === "not_set_up" ? "The media catalogue is not set up." : "Media health is not available."),
  });
  part.reload();
  return h("section", { class: "card" }, h("h2", {}, "Archive media health"), part.node);
}

function decoderHealth(view, ctx) {
  const cursor = ctx.filters.after;
  const pageLink = (after) => link("recordings", { tab: "decoders", filters: { after } });
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: (signal) => get("/recordings/decoders", { after: cursor }, signal),
    show: ({ decoders, partial, after }) => [
      partial && note("These figures are for this page, not the whole archive. Recordings and skipped minutes can appear on more than one page."),
      decoders.length ? [
        note("Totals are per decoder build. A minute counts as skipped if at least one channel was skipped. The packet check error rate is failed out of all reported passes and failures."),
        table({ label: "Decoder health", rows: decoders, columns: [decoder,
          { label: "Recordings", num: true, cell: (d) => count(d.recordings) }, ...totals,
          { label: "Error rate", num: true, cell: (d) => d.error_rate == null ? "Not known" : `${(d.error_rate * 100).toFixed(2)}%` },
          { label: "Example found spans", cls: "txt", cell: (d) => d.recording
            ? anchor(foundAt(d), recordingLink(d.recording), { cls: "link" }) : "None" },
        ] }),
      ] : note(cursor ? "No decoder measurements remain on this page." : "No decoder minute measurements are known."),
      (cursor || after) && h("div", { class: "acts" },
        cursor && anchor("First measurement page", pageLink()),
        after && anchor("Next measurement page", pageLink(after))),
    ],
  });
  view.append(h("section", {}, h("h2", {}, "Decoder health"), part.node));
  part.reload();
}

function errors({ job, runs }) {
  const list = [
    job?.technical.error && `Decoding failed. ${problemOf(job.technical.error)}`,
    job?.technical.import_error && "The result could not be imported.",
    job?.state === "stalled" && "A job for this recording has stalled.",
    runs[0]?.result === "failed" && "The last run of the decoders failed.",
  ].filter(Boolean);
  return list.length ? h("ul", { class: "plain" }, list.map((text) => h("li", { class: "problem" }, text)))
    : h("p", { class: "quiet" }, "No error is known.");
}

function sideBySide(one) {
  const { plan } = one;
  const cell = (value) => (plan.state === "planned" ? value() : plan.state === "not_planned" ? "Nothing planned" : "Schedule unknown");
  return table({ label: "Planned and actual", columns: [
    { label: "", cell: (r) => r[0] }, { label: "Planned", cell: (r) => cell(r[1]) }, { label: "Actual", cell: (r) => r[2] },
  ], rows: [
    ["Start", () => full(plan.start), full(one.start)],
    ["End", () => full(plan.end), one.end ? full(one.end) : "Not known"],
    ["Band", () => band(plan), band(one)],
    ["Receiver", () => radio(plan.receiver), radio(one.receiver)],
  ] });
}

function audio(ctx, uid) {
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: async (signal) => {
      const { checked, media } = await get("/recordings/media", { recording: uid }, signal);
      return { checked, found: media[uid] };
    },
    show: ({ checked, found: { state, expected, missing } }) => {
      if (state === "none") return h("p", { class: "quiet" }, "No call of this recording has stored audio.");
      const words = state === "media_missing" ? `${count(missing)} of ${count(expected)} audio files are missing.`
        : state === "available" ? `All ${count(expected)} audio files are there.`
          : "The storage of these files cannot be used now, so they could not be checked.";
      return h("p", { class: state === "available" ? undefined : "problem" }, words, " ", h("small", { class: "quiet" }, `Checked ${time(checked)}`));
    },
  });
  part.reload();
  return part.node;
}

function drawOne(ctx, one) {
  const { settings: set } = one;
  const own = { filters: { recording: one.recording } };
  const time_of = (d) => (d.searched === null ? "Not known" : `${length(d.searched_seconds)}${one.seconds ? ` of ${length(one.seconds)}` : ""}`);
  return h("div", {},
    one.loading && note(LOADING),
    h("div", { class: "acts one-acts" }, h("span", { class: "states" }, one.states.map(recordingState)),
      possibleMatches(one, ctx.signal),
      anchor("See its items", link("search", own), { cls: "btn small", icon: "search" }),
      anchor("See its spectrum", link("workbench", own), { cls: "btn small", icon: "wave" }),
      anchor("All recordings", link("recordings"), { cls: "btn small" })),
    h("section", {}, h("h2", {}, "Planned and actual"), sideBySide(one)),
    h("div", { class: "two" },
      h("section", { class: "card" }, h("h2", {}, "Settings"), facts([
        ["Length", length(one.seconds)], ["Centre", one.centre_hz === null ? "Not known" : mhz(one.centre_hz)],
        ["Sample rate", one.rate === null ? "Not known" : hz(one.rate)], ["Usable width", set.usable_hz ? hz(set.usable_hz) : undefined],
        ["Gain", set.gain === null ? "Not known" : String(set.gain)], ["Format", set.format], ["Stage", one.stage], ["Pass", set.pass_name],
        ["Dropped samples", Number.isInteger(set.dropped) && set.dropped >= 0 ? count(set.dropped) : "Not known"],
        ["Breaks inside", set.breaks === undefined ? "Not known" : `${count(set.breaks)}, ${seconds(set.lost_seconds)} lost`],
        ["Rows copied", count(one.rows)],
      ])),
      h("section", { class: "card" }, h("h2", {}, "Errors"), errors(one), h("h3", {}, "Stored audio"), audio(ctx, one.recording),
        one.job && [h("h3", {}, "Processing"), facts([["State", jobState(one.job.state)], ["Attempt", count(one.job.attempt)],
          ["Last sign of life", one.job.seen ? full(one.job.seen) : "Not known"], ["Imported", one.job.loaded ? full(one.job.loaded) : "Not yet"]])])),
    h("section", { class: "card" }, h("h2", {}, "Media coverage"), mediaCoverage(one.coverage)),
    clipHealth(ctx),
    h("section", {}, h("h2", {}, "What was searched"),
      one.decoders.length ? table({ label: "Decoders", rows: one.decoders, columns: [
        decoder,
        { label: "Channels", num: true, cell: (d) => measured(d.channels) },
        { label: "Time covered", num: true, cell: time_of },
        { label: "Searched from the start", cls: "txt", cell: (d) => (d.searched?.length ? spans(d.searched) : "") },
        { label: "Found from the start", cls: "txt", cell: foundAt },
        { label: "Rows copied", num: true, cell: (d) => count(d.rows) }, ...totals,
      ] }) : h("p", { class: "quiet" }, "It is not known what was searched.")),
    h("details", { class: "card" }, h("summary", {}, "Technical detail"), facts([
      ["Identifier", h("code", {}, one.recording)],
      ["Receiver", one.receiver],
      ...one.decoders.map((d) => [d.name, h("code", {}, d.version)]),
      ["Worker", one.job?.technical.worker], ["Decoder error", one.job?.technical.error], ["Import error", one.job?.technical.import_error],
      ...one.runs.map((run, i) => [`Run ${one.runs.length - i}`, [run.result, run.started, run.version].filter(Boolean).join(", ")]),
    ])));
}

/* ---------- Processing ---------- */

function jobs(view, ctx) {
  const pill = ([state, n]) => {
    const current = ctx.filters.state?.[0] === state;
    return h("a", { class: "btn small pill", href: link("recordings", { tab: "jobs", filters: { state: current ? "" : state } }), "aria-current": current && "true" },
      `${(JOB[state] || [state])[0]}: ${count(n)}`);
  };
  const part = region(ctx, {
    label,
    load: (signal) => get("/recordings/jobs", ctx.filters, signal),
    show: (data) => {
      if (data.queue === "none") return message("empty", { title: "There is no processing queue", text: "This database was filled without one, so no job is known." });
      return h("div", {},
        data.queue === "paused" && note("The queue is paused. Jobs that run now will finish, and no other starts."),
        h("div", { class: "acts pills" }, Object.entries(data.counts).map(pill)),
        data.jobs.length ? paged(ctx, data, { label: "Processing jobs", columns: [
          { label: "Job", order: (j) => j.job, cell: (j) => j.job.slice(0, 10) },
          { label: "State", order: (j) => (JOB[j.state] || [j.state])[0], cell: (j) => jobState(j.state) },
          { label: "Recording", order: (j) => j.start ? Date.parse(j.start) : null, cell: (j) => (j.recording ? h("a", { href: recordingLink(j.recording) }, full(j.start)) : "Not imported, so its time is not known") },
          { label: "Length", order: (j) => j.seconds, num: true, cell: (j) => length(j.seconds) },
          { label: "Attempt", order: (j) => j.attempt, num: true, cell: (j) => count(j.attempt) },
          { label: "Last sign of life", order: (j) => j.seen ? Date.parse(j.seen) : null, cell: (j) => (j.seen ? h("span", { "data-tip": full(j.seen) }, ago(j.seen)) : "None yet") },
          { label: "Problem", cls: "txt", cell: (j) => [j.technical.error && problemOf(j.technical.error), j.technical.import_error && "The result could not be imported."].filter(Boolean).join(" ") },
          { label: "", cell: (j) => h("details", {}, h("summary", {}, "Technical detail"), facts([
            ["Job", j.job], ["Worker", j.technical.worker || "None"], ["Crashes", count(j.crashes)], ["Error", j.technical.error], ["Import error", j.technical.import_error]])) },
        ] }) : message("empty", { title: "No job is in this state", text: "Choose another state." }),
        data.more && h("p", { class: "quiet small" }, "Jobs can change state between pages. Refresh to update earlier rows."));
    },
  });
  const reach = parts(ctx);
  view.append(part.node, h("section", { class: "card" }, h("h2", {}, "What can be reached"), reach.node));
  part.reload();
  reach.reload();
}

export default {
  title: "Recordings",
  styles: true,
  render(view, ctx) {
    const uid = ctx.filters.recording?.[0];
    if (uid) {
      view.append(...ctx.head("One recording"));
      const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
        load: (signal) => get(`/recordings/${encodeURIComponent(uid)}`, {}, signal),
        show: (one) => drawOne(ctx, one),
      });
      view.append(part.node);
      part.reload();
      return;
    }
    const work = ctx.tab === "jobs";
    const control = ctx.tab === "operations";
    const decoders = ctx.tab === "decoders";
    view.append(...ctx.head("What was recorded, what was read from it and what is missing"),
      tabs("Recordings", [["Recordings", link("recordings"), !work && !control && !decoders],
        ["Decoder health", link("recordings", { tab: "decoders" }), decoders],
        ["Processing", link("recordings", { tab: "jobs" }), work],
        ["Operations", link("recordings", { tab: "operations" }), control]]));
    (control ? operations : work ? jobs : decoders ? decoderHealth : list)(view, ctx);
    if (control) view.append(groupingDiagnostics(ctx));
  },
};
