// A briefing on what was heard, what needs attention and what can be reached.
import { link } from "../core/address.js";
import { ApiError, get } from "../core/api.js";
import { columns } from "../core/chart.js";
import { h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { count, mhz } from "../core/format.js";
import { schemeName } from "../core/names.js";
import { anchor, choice, facts, note, tabs } from "../core/parts.js";
import { STATES } from "../core/results.js";
import { message, region } from "../core/states.js";
import { path as suggestions } from "../core/suggestions.js";
import { ago, date, dateOf, full, moment, time, zone } from "../core/time.js";
import { gapState, jobState, length, LOADING, moments, parts, recordingLink, recordings as amount, recordingState } from "./recordings.js";

const HOUR = 3600e3;
const EACH = 8; // problems of one kind that are listed one by one
const WINDOWS = [["night", "Last night"], ["today", "Today"], ["24h", "Last 24 hours"], ["7d", "Last 7 days"]];
const KINDS = [["call", "Calls"], ["message", "Messages"], ["signal", "Unknown signals"]];
const SERIES = [["heard", "Calls & Messages", ["call", "message"]], ["unknown", "Unknown signals", ["signal"]]];
const SERIES_CHOICES = [...SERIES.map(([key, label]) => [key, label]), ["all", "All"]];
const iso = (t) => new Date(t).toISOString();

const shift = (day, by) => new Date(Date.parse(`${day}T00:00Z`) + by * 24 * HOUR).toISOString().slice(0, 10);

/** From 18:00 to 08:00 in the chosen zone, widened to whole hours of UTC, which is how counts are kept. */
function night(given) {
  const last = shift(dateOf(Date.now()), -1);
  const valid = /^\d{4}-\d\d-\d\d$/.test(given || "") && !Number.isNaN(Date.parse(`${given}T00:00Z`)) && given <= last;
  const day = valid ? given : last;
  const from = Math.floor(moment(`${day}T18:00`) / HOUR) * HOUR;
  const to = Math.ceil(moment(`${shift(day, 1)}T08:00`) / HOUR) * HOUR;
  return { day, last, from: iso(from), to: iso(to) };
}

/** Summaries count whole UTC hours. Include the hour in progress, even at midnight. */
function recent(window, now = Date.now()) {
  const to = (Math.floor(now / HOUR) + 1) * HOUR;
  const from = window === "today" ? Math.floor(moment(`${dateOf(now)}T00:00`) / HOUR) * HOUR
    : to - (window === "24h" ? 24 : 168) * HOUR;
  return { from: iso(from), to: iso(to) };
}

/** Several cards use the same input. Share the in-flight request but allow a later retry. */
function shared(load) {
  let pending;
  return () => (pending ??= load().finally(() => { pending = undefined; }));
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

/** The parts of the recordings inside the period. Time that several cover counts once. */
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

function coverage(when, loadTimeline, isNight) {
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
          : h("p", {}, `No recording is known for this ${isNight ? "night" : "period"}.`, newest && [" The newest one started ", h("a", { href: recordingLink(newest.recording) }, full(newest.start)), "."]),
        unknown && h("p", { class: "quiet small" }, "The schedule is unknown for some of the time without a recording. ", h("a", { href: all }, "See the gaps")),
        out.length ? lines(out) : h("p", { class: "quiet" }, timeline.loading ? "No problem is known so far." : "No problem is known in these recordings."),
        nights.length > 0 && [h("h3", {}, isNight ? "Processing, for any night" : "Processing, for all recordings"), lines(nights)]);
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

const search = (when, filters) => link("search", { filters: { ...when, ...filters } });
const amountOf = (n) => `${count(n)} ${n === 1 ? "record" : "records"}`;

function totals(when, isNight, load) {
  const tile = (label, n, filters) => h("a", { class: "tile", href: search(when, filters) },
    h("span", {}, label), h("b", {}, count(n)), h("small", {}, `${n === 1 ? "record" : "records"} ${isNight ? "this night" : "in this period"}`));
  return {
    load,
    show: (counts) => {
      const of = Object.fromEntries(counts.kinds.map(({ kind, events }) => [kind, events]));
      return h("div", {}, counts.loading && note(LOADING),
        h("section", { class: "tiles", "aria-label": "Counts" }, KINDS.map(([kind, label]) => tile(label, of[kind] || 0, { kind })),
          tile("Encrypted", counts.encrypted, { encrypted: "yes", routine: "yes" })),
        h("p", { class: "quiet small home-count-note" }, "One transmission can have several records. ",
          anchor("Browse calls and conversations", link("calls", { filters: when }), { cls: "" })));
    },
  };
}

function hourly(when, window, loadCounts, loadTimeline) {
  return {
    load: async () => {
      const [counts, timeline] = await Promise.all([loadCounts(), loadTimeline()]);
      return { counts, timeline };
    },
    show: ({ counts, timeline }) => {
      const byHour = new Map(counts.hours.map(({ hour, kinds }) => [Date.parse(hour), kinds]));
      const { spans } = covered(timeline);
      const chart = (selected) => {
        const shown = SERIES.filter(([key]) => selected === "all" || key === selected);
        const rows = [];
        for (let t = Date.parse(when.from); t < Date.parse(when.to); t += HOUR) {
          const kinds = byHour.get(t);
          const recorded = kinds || spans.some(([a, b]) => a < t + HOUR && b > t);
          const own = { from: iso(t), to: iso(t + HOUR) };
          const clock = time(t);
          const values = shown.map(([, , kind]) => recorded ? {
            value: kind.reduce((sum, key) => sum + (kinds?.[key] || 0), 0), href: search(own, { kind }),
          } : null);
          rows.push({ label: `${date(t)}, ${clock}`, short: window === "7d" ? date(t) : clock.slice(0, 5), values });
        }
        return columns({ label: "Records in each hour", rows, x: "Hour", series: shown.map(([, label]) => label), unit: "records" });
      };
      const plot = h("div", {}, chart("heard"));
      const controls = choice("Chart series", SERIES_CHOICES, "heard", (selected) => {
        for (const [i, [key]] of SERIES_CHOICES.entries()) controls.children[i].setAttribute("aria-pressed", String(key === selected));
        plot.replaceChildren(chart(selected));
      });
      const frames = counts.kinds.find(({ kind }) => kind === "frame")?.events || 0;
      return h("div", { class: "home-hourly" }, controls, plot,
        h("p", { class: "quiet small" }, window !== "night" && "Counts use whole hours, including the current hour so far. ", "The chart leaves out ",
          h("a", { href: search(when, { kind: "frame", routine: "yes" }) }, `${count(frames)} control frames`), ". ",
          anchor("Browse trunked activity", link("trunked", { filters: when }), { cls: "" })));
    },
  };
}

function first(when, expanded, here) {
  return {
    load: (signal) => get("/recordings/first-heard", { ...when, limit: expanded ? 200 : 5 }, signal),
    show: ({ identities, more }) => (identities.length
      ? h("div", {}, h("ul", { class: "plain" }, identities.map((one) =>
        h("li", {}, h("a", { href: link("identity", { filters: { ...when, id: one.id, routine: "yes" } }) },
          `${schemeName(one.scheme)} ${one.name || one.value}`),
          h("span", { class: "quiet", "data-tip": full(one.first) }, ago(one.first))))),
      expanded ? h("p", { class: "quiet small" }, more && "Only the latest 200 can be shown. ", anchor("Show the latest five", here(false), { cls: "" }))
        : more && h("p", { class: "small" }, anchor("View all first heard", here(true), { cls: "" })))
      : h("p", { class: "quiet" }, "Nobody new was heard.")),
  };
}

function protocols(when, load) {
  return {
    load,
    show: ({ types }) => {
      const named = types.filter(({ type }) => type && type !== "unknown");
      return named.length ? h("ul", { class: "plain" }, named.slice(0, EACH).map(({ type, title, events }) =>
        h("li", {}, anchor(title || type, search(when, { type, routine: "yes" }), { cls: "" }), h("span", { class: "num" }, amountOf(events)))))
        : h("p", { class: "quiet" }, "No named protocols in this period.");
    },
  };
}

function summaryStatus(when, load) {
  const breakdown = (rows, key, filter, name) => facts(rows.map((row) => [name(row[key]),
    row[key] ? anchor(amountOf(row.events), search(when, { [filter]: row[key], routine: "yes" }), { cls: "" }) : amountOf(row.events)]));
  return {
    load,
    show: ({ faint, receivers, checks }) => h("div", {},
      faint && facts([["Faint bursts", count(faint.bursts)], ["Energy-only windows", count(faint.windows)]]),
      (receivers?.length || checks?.length) && h("details", {}, h("summary", {}, "Records by receiver and check"),
        receivers?.length > 0 && [h("h3", {}, "Receivers"), breakdown(receivers, "receiver", "receiver", (name) => name || "Unknown receiver")],
        checks?.length > 0 && [h("h3", {}, "Checks"), breakdown(checks, "checked", "check", (state) => STATES[state] || state)])),
  };
}

/** The list is cheap, but a follow report runs its search. Do not fan them all out at once. */
async function following(signal) {
  const { follows } = await get("/follows", {}, signal);
  const deadline = AbortSignal.timeout(12_000);
  const bounded = AbortSignal.any([signal, deadline]);
  let unread = 0;
  try {
    for (let i = 0; i < follows.length; i += 2) {
      const reports = await Promise.all(follows.slice(i, i + 2).map(({ id }) => get(`/follows/${id}`, {}, bounded)));
      for (const report of reports) unread += report.new + report.late;
    }
  } catch (error) {
    if (deadline.aborted && !signal.aborted) throw new ApiError({ code: "too_slow", message: "The unread following count did not finish.", retry: true });
    throw error;
  }
  return { unread, empty: !follows.length };
}

function quickFollows(ctx, when) {
  const options = region(ctx, {
    load: async (signal) => {
      const { identities } = await get("/summary/identities", { ...when, limit: 30 }, signal);
      const groups = identities.filter(({ identity, uses }) => identity.scheme.endsWith("-group") && uses.some(({ role }) => role === "group"));
      if (groups.length) return groups.slice(0, 3).map(({ identity: one }) =>
        [one.name || `${schemeName(one.scheme)} ${one.value}`, { id: one.id, role: "group" }]);
      const { channels } = await get("/summary/channels", { limit: 1000 }, signal);
      return channels.toSorted((a, b) => b.events - a.events).slice(0, 3).map(({ freq_hz }) => [mhz(freq_hz), { freq: freq_hz }]);
    },
    show: (rows) => rows.length ? h("div", {}, h("p", { class: "quiet small" }, "Open a talkgroup or channel in Search and choose Follow."),
      h("ul", { class: "plain" }, rows.map(([label, filters]) => h("li", {}, anchor(label, search({}, filters), { cls: "" })))))
      : h("p", { class: "quiet small" }, "No active talkgroups or channels were found."),
  });
  let opened = false;
  return h("details", { on: { toggle: ({ target }) => {
    if (target.open && !opened) { opened = true; options.reload(); }
  } } }, h("summary", {}, "Find something to follow"), options.node);
}

function actions(ctx, when) {
  const action = (label, href, load, extra) => region(ctx, {
    load: async (signal) => {
      try {
        return await load(signal);
      } catch (error) {
        if (error instanceof ApiError && error.code === "not_migrated") return { unavailable: true };
        throw error;
      }
    },
    show: (data) => {
      if (data.unavailable) return h("p", { class: "quiet small" }, `${label}: not set up`);
      const total = count(data.unread);
      const spoken = data.more ? `more than ${total}` : total;
      return h("div", {}, h("a", { class: "home-action", href, "aria-label": `${label}: ${spoken}` },
        h("span", {}, label), h("b", { class: "num" }, data.more ? `${total}+` : total)), extra?.(data));
    },
  });
  const alerts = action("Unread alerts", link("alerts"), (signal) => get("/alerts/count", {}, signal));
  const follows = action("Unread following items", link("following"), following, ({ empty }) => empty && quickFollows(ctx, when));
  const names = action("Open name suggestions", link("tags", { tab: "names" }), async (signal) => {
    try {
      const { open_count, more } = await get(`${suggestions}/overview`, {}, signal);
      return { unread: open_count, more };
    } catch (error) {
      // An older viewer has no overview. Do not download the full subject list to count it.
      if (error instanceof ApiError && error.status === 404) return { unavailable: true };
      throw error;
    }
  });
  // These tables are optional on read-only search copies. A follow count also runs searches.
  const more = h("details", { on: { toggle: ({ target }) => {
    if (target.open) { follows.reload(); names.reload(); }
  } } }, h("summary", {}, "Following and name suggestions"), follows.node, names.node);
  alerts.reload();
  return h("section", { class: "card home-queue" }, h("h2", {}, "Action queue"), alerts.node, more,
    anchor("Open Following", link("following"), { cls: "btn small" }));
}

export default {
  title: "Home",
  styles: true,
  render(view, ctx) {
    const requested = ctx.filters.window?.[0];
    const window = WINDOWS.some(([key]) => key === requested) ? requested : "night";
    const home = (filters) => link("home", { ...ctx.address, filters });
    const switcher = () => tabs("Home time window", WINDOWS.map(([key, label]) => [label,
      home(key === "night" ? { night: ctx.filters.night } : { window: key }), key === window]));
    const [asked] = ctx.filters.night || [];
    const show = (period) => {
      if (ctx.signal.aborted) return;
      redraw(() => {
        view.replaceChildren();
        this.draw(view, ctx, window, period, home, switcher());
      });
    };
    if (window !== "night") return show(recent(window));
    if (asked) return show(night(asked));
    const { last } = night();
    view.append(...ctx.head(), switcher(), message("loading", { title: "Finding the latest night" }));
    get("/recordings/latest-night", { last, zone: zone() }, ctx.signal)
      .then(({ night: day }) => show(night(day ?? last)), () => show(night(last))); // the cards report their own errors
  },
  draw(view, ctx, window, { day, last, from, to }, home, switcher) {
    const isNight = window === "night";
    const older = isNight && !ctx.filters.night && day !== last;
    const when = { from, to };
    const plain = { ...ctx, address: { ...ctx.address, filters: {} } }; // the window is a place, not a filter
    const go = (by) => home({ night: shift(day, by) });
    const expanded = ctx.filters.first?.[0] === "all";
    const heard = (all) => home({ ...(isNight ? { night: day } : { window }), first: all ? "all" : null });
    const card = (title, ...bodies) => {
      const own = bodies.map((body) => (body.node ? body : region(plain, body)));
      own.forEach((part) => part.reload());
      return h("section", { class: "card" }, h("h2", {}, title), own.map((part) => part.node));
    };
    const loadTimeline = shared(() => get("/recordings/timeline", when, ctx.signal));
    const loadCounts = shared(() => get("/summary/counts", when, ctx.signal));
    const counts = region(plain, totals(when, isNight, loadCounts));
    counts.reload();
    const status = card("System status", parts(ctx), summaryStatus(when, loadCounts));
    status.classList.add("home-status");
    view.append(
      ...ctx.head(moments(from, to), h("div", { class: "acts" },
        anchor("Daily summary", link("day"), { cls: "btn small", icon: "clock" }),
        isNight && anchor("Earlier night", go(-1), { cls: "btn small" }), isNight && day < last && anchor("Later night", go(1), { cls: "btn small" }))),
      switcher,
      ...(older ? [note("Nothing was recorded last night. This is the newest night with a recording.")] : []),
      counts.node,
      card("Hour by hour", hourly(when, window, loadCounts, loadTimeline)),
      actions(plain, when),
      card("Heard for the first time", first(when, expanded, heard)),
      card("Top protocols", protocols(when, loadCounts)),
      status,
      card(isNight ? (day === last ? "Last night" : `The night of ${date(from)}`) : "Recording coverage", coverage(when, loadTimeline, isNight), missing(when)));
  },
};
