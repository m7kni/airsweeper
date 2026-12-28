// Last night: what was heard, what went wrong and whether everything can be reached.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { columns } from "../core/chart.js";
import { h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { count } from "../core/format.js";
import { anchor, note } from "../core/parts.js";
import { schemeName } from "../core/results.js";
import { region } from "../core/states.js";
import { ago, date, dateOf, full, moment, time } from "../core/time.js";
import { gapState, isProblem, jobState, length, LOADING, moments, parts, recordingLink, recordings as amount, recordingState } from "./recordings.js";

const HOUR = 3600e3;
const NIGHTS = 10; // how many nights Home looks at to find one with a recording
const EACH = 8; // problems of one kind that are listed one by one
const KINDS = [["call", "Calls"], ["message", "Messages"], ["signal", "Unknown signals"]];

const shift = (day, by) => new Date(Date.parse(`${day}T00:00Z`) + by * 24 * HOUR).toISOString().slice(0, 10);

/** From 18:00 to 08:00 in the chosen zone, widened to whole hours of UTC, which is how counts are kept. */
function night(given) {
  const last = shift(dateOf(Date.now()), -1);
  const valid = /^\d{4}-\d\d-\d\d$/.test(given || "") && !Number.isNaN(Date.parse(`${given}T00:00Z`)) && given <= last;
  const day = valid ? given : last;
  const from = Math.floor(moment(`${day}T18:00`) / HOUR) * HOUR;
  const to = Math.ceil(moment(`${shift(day, 1)}T08:00`) / HOUR) * HOUR;
  return { day, last, from: new Date(from).toISOString(), to: new Date(to).toISOString() };
}

/** Last night, or the newest night with a recording if nothing was recorded since. */
async function newestNight(signal) {
  const newest = async (span) => (await get("/recordings", { ...span, limit: 1 }, signal)).recordings[0];
  const { last } = night();
  try {
    for (let day = last, i = 0; i < NIGHTS; i += 1) {
      const { from, to } = night(day);
      if (await newest({ from, to })) return day;
      const before = await newest({ to: from });
      if (!before) break;
      day = [dateOf(before.end || before.start), shift(day, -1)].sort()[0]; // a gap can be long
    }
  } catch (error) {
    if (signal.aborted) throw error; // otherwise the parts of the page say what is wrong
  }
  return last;
}

/** One line for each problem, with a link to it. */
function problems(when, timeline, jobs) {
  const out = [];
  const add = (list, line, all) => {
    out.push(...list.slice(0, EACH).map(line));
    if (list.length > EACH) out.push([h("a", { href: all }, `${count(list.length - EACH)} more like this`), ""]);
  };
  for (const state of ["failed", "import_failed", "waiting"]) {
    add(timeline.recordings.filter((one) => one.states.includes(state)),
      (one) => [recordingState(state), h("a", { href: recordingLink(one.recording) }, `${full(one.start)}, ${one.receiver || "receiver unknown"}`)],
      link("recordings", { filters: { ...when, state } }));
  }
  const gaps = timeline.receivers.flatMap(({ receiver, gaps: own }) => own.map((gap) => ({ ...gap, receiver })));
  for (const state of ["not_recorded", "not_loaded"]) {
    add(gaps.filter((gap) => gap.state === state),
      (gap) => [gapState(state), h("a", { href: link("recordings", { filters: { from: gap.start, to: gap.end } }) }, `${moments(gap.start, gap.end)}, ${gap.receiver}`)],
      link("recordings", { filters: when }));
  }
  const nights = ["failed", "import_failed", "stalled", "waiting"].filter((state) => jobs.counts[state])
    .map((state) => [jobState(state), h("a", { href: link("recordings", { tab: "jobs", filters: { state } }) },
      `${count(jobs.counts[state])} ${jobs.counts[state] === 1 ? "job" : "jobs"}`)]);
  return { out, nights };
}

const lines = (list) => h("ul", { class: "plain problems" }, list.map((line) => h("li", {}, line)));

/** The parts of the recordings that lie in the night. Time that several of them cover counts once. */
function covered({ from, to, recordings }) {
  const spans = recordings.filter((one) => one.end)
    .map((one) => [Math.max(Date.parse(one.start), Date.parse(from)), Math.min(Date.parse(one.end), Date.parse(to))]);
  let [end, total] = [-Infinity, 0];
  for (const [a, b] of spans) {
    total += Math.max(0, b - Math.max(a, end));
    end = Math.max(end, b);
  }
  return { spans, seconds: total / 1000 };
}

function lastNight(when, loadTimeline) {
  return {
    load: async (signal) => {
      const [timeline, jobs] = await Promise.all([loadTimeline(), get("/recordings/jobs", { limit: 1 }, signal)]);
      const newest = timeline.recordings.length ? null : (await get("/recordings", { limit: 1 }, signal)).recordings[0];
      return { timeline, jobs, newest };
    },
    show: ({ timeline, jobs, newest }) => {
      const { recordings, receivers } = timeline;
      const { out, nights } = problems(when, timeline, jobs);
      const unknown = receivers.some(({ gaps }) => gaps.some((gap) => gap.state === "unknown"));
      const silent = recordings.filter((one) => one.states.includes("silent")).length;
      const all = link("recordings", { filters: when });
      return h("div", {},
        recordings.length
          ? h("p", {}, h("a", { href: all }, `${count(recordings.length)}${timeline.more ? "+" : ""} ${recordings.length === 1 ? "recording" : "recordings"}`),
            `, ${timeline.more ? "at least " : ""}${length(covered(timeline).seconds)} covered.`, silent > 0 && ` ${count(silent)} searched with nothing found.`)
          : h("p", {}, "No recording is known for this night.", newest && [" The newest one started ", h("a", { href: recordingLink(newest.recording) }, full(newest.start)), "."]),
        unknown && h("p", { class: "quiet small" }, "The schedule is unknown for some of the time without a recording. ", h("a", { href: all }, "See the gaps")),
        out.length ? lines(out) : h("p", { class: "quiet" }, timeline.loading ? "No problem is known so far." : "No problem is known in these recordings."),
        nights.length > 0 && [h("h3", {}, "Processing, for any night"), lines(nights)]);
    },
  };
}

/** The files can be slow, so they are looked for apart from everything else. */
const missing = (when) => ({
  load: (signal) => get("/recordings", { ...when, state: "media_missing", limit: EACH }, signal),
  show: ({ recordings, unchecked, after }) => h("div", {},
    recordings.length > 0 && lines(recordings.map((one) => [recordingState("media_missing"),
      h("a", { href: recordingLink(one.recording) }, `${full(one.start)}, ${count(one.media.missing)} of ${count(one.media.expected)} files`)])),
    after && h("p", { class: "small" }, h("a", { href: link("recordings", { filters: { ...when, state: "media_missing" } }) }, "Look for more missing files")),
    unchecked > 0 && note(`The audio files of ${amount(unchecked)} could not be checked, because their storage cannot be used now.`),
    !recordings.length && !unchecked && !after && h("p", { class: "quiet small" }, "No audio file is missing.")),
});

const counted = (when, loadTimeline) => ({
  load: async (signal) => {
    const [counts, timeline] = await Promise.all([get("/summary/counts", when, signal), loadTimeline()]);
    return { counts, timeline };
  },
  show: ({ counts, timeline }) => {
    const of = Object.fromEntries(counts.kinds.map(({ kind, events }) => [kind, events]));
    const search = (filters, own = when) => link("search", { filters: { ...own, ...filters } });
    const tile = (label, n, filters) => h("a", { class: "tile", href: search(filters) }, h("span", {}, label), h("b", {}, count(n)), h("small", {}, n === 1 ? "record this night" : "records this night"));
    const byHour = new Map(counts.hours.map(({ hour, kinds }) => [Date.parse(hour), kinds]));
    const { spans } = covered(timeline);
    const rows = [];
    for (let t = Date.parse(when.from); t < Date.parse(when.to); t += HOUR) {
      const kinds = byHour.get(t);
      const recorded = kinds || spans.some(([a, b]) => a < t + HOUR && b > t);
      const own = { from: new Date(t).toISOString(), to: new Date(t + HOUR).toISOString() };
      const value = KINDS.reduce((sum, [kind]) => sum + (kinds?.[kind] || 0), 0);
      rows.push({ label: `${date(t)}, ${time(t)}`, short: time(t).slice(0, 5), values: [recorded ? { value, href: search({}, own) } : null] });
    }
    return h("div", {},
      counts.loading && note(LOADING),
      h("section", { class: "tiles", "aria-label": "Counts" }, KINDS.map(([kind, label]) => tile(label, of[kind] || 0, { kind })),
        tile("Encrypted", counts.encrypted, { encrypted: "yes", routine: "yes" })),
      h("p", {}, "One transmission can have several records. ",
        anchor("Browse calls and conversations", link("calls", { filters: when }), { cls: "" })),
      h("section", { class: "card" }, h("h2", {}, "Hour by hour"),
        columns({ label: "Records in each hour", rows, x: "Hour", series: ["Records"], unit: "records" })),
      h("p", { class: "quiet small frames" }, "The chart leaves out ",
        h("a", { href: search({ kind: "frame", routine: "yes" }) }, `${count(of.frame || 0)} control frames`), ". ",
        anchor("Browse trunked activity", link("trunked", { filters: when }), { cls: "" })));
  },
});

const first = (when) => ({
  load: (signal) => get("/recordings/first-heard", { ...when, limit: 5 }, signal),
  show: ({ identities, more }) => (identities.length
    ? h("div", {}, h("ul", { class: "plain" }, identities.map((one) =>
      h("li", {}, h("a", { href: link("identity", { filters: { ...when, id: one.id, routine: "yes" } }) },
        `${schemeName(one.scheme)} ${one.name || one.value}`),
        h("span", { class: "quiet", "data-tip": full(one.first) }, ago(one.first))))),
    more && h("p", { class: "quiet small" }, "Only the latest five are shown."))
    : h("p", { class: "quiet" }, "Nobody new was heard.")),
});

export default {
  title: "Home",
  styles: true,
  render(view, ctx) {
    const [asked] = ctx.filters.night || [];
    if (asked) {
      this.draw(view, ctx, night(asked));
      return;
    }
    view.append(...ctx.head());
    newestNight(ctx.signal).then((day) => redraw(() => {
      view.replaceChildren();
      this.draw(view, ctx, night(day));
    }), () => {}); // the reader has left
  },
  draw(view, ctx, { day, last, from, to }) {
    const older = !ctx.filters.night && day !== last;
    const when = { from, to };
    const plain = { ...ctx, address: { ...ctx.address, filters: {} } }; // the night is a place, not a filter
    const go = (by) => link("home", { filters: { night: shift(day, by) } });
    const card = (title, ...bodies) => {
      const own = bodies.map((body) => (body.node ? body : region(plain, body)));
      own.forEach((part) => part.reload());
      return h("section", { class: "card" }, h("h2", {}, title), own.map((part) => part.node));
    };
    // Share the request across the two cards, but let either retry after it finishes.
    let pending;
    const loadTimeline = () => (pending ??= get("/recordings/timeline", when, ctx.signal).finally(() => { pending = undefined; }));
    const counts = region(plain, counted(when, loadTimeline));
    counts.reload();
    view.append(
      ...ctx.head(moments(from, to), h("div", { class: "acts" },
        anchor("Daily summary", link("day"), { cls: "btn small", icon: "clock" }),
        anchor("Earlier night", go(-1), { cls: "btn small" }), day < last && anchor("Later night", go(1), { cls: "btn small" }))),
      ...(older ? [note("Nothing was recorded last night. This is the newest night with a recording.")] : []),
      h("div", { class: "night-columns" },
        h("div", {}, card(day === last ? "Last night" : `The night of ${date(from)}`, lastNight(when, loadTimeline), missing(when)),
          h("section", { class: "card" }, h("h2", {}, "Following"),
            h("p", {}, "Check new calls and late imports since you last marked them as seen."),
            anchor("Open Following", link("following"), { cls: "btn small" })),
          card("Heard for the first time", first(when)), card("What can be reached", parts(ctx))),
        h("div", {}, counts.node)));
  },
};
