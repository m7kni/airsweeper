// A date always names the same London day, even when the reader changes the display clock.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { redraw } from "../core/focus.js";
import { count, mhz } from "../core/format.js";
import { schemeName } from "../core/names.js";
import { anchor, button, field, note } from "../core/parts.js";
import { rememberFilters } from "../core/router.js";
import { message } from "../core/states.js";
import { full, time } from "../core/time.js";
import { toast } from "../core/toast.js";
import { playButton } from "../panel/conversation.js";
import { length } from "./recordings.js";

const calendarDate = (date, dateStyle = "full") =>
  new Date(date).toLocaleDateString("en-GB", { dateStyle, timeZone: "UTC" });
const at = (date) => link("day", { filters: { date } });
const move = (date, n) => new Date(Date.parse(date) + n * 86400000).toISOString().slice(0, 10);
const items = (n, what) => `${count(n)} ${what}${n === 1 ? "" : "s"}`;
const rate = (n) => n.toLocaleString("en-GB", { maximumSignificantDigits: 3 });
const text = (label, href) => anchor(label, href, { cls: "" });
const sub = (...words) => h("p", { class: "small quiet" }, words);
const card = (title, ...parts) => h("section", { class: "card" }, h("h2", {}, title), parts);
const search = ({ from, to }, filters) => link("search", { filters: { from, to, ...filters } });
const recordings = ({ from, to }) => link("recordings", { filters: { from, to } });

async function share(date) {
  const url = new URL(at(date), location.href).href;
  try {
    await navigator.clipboard.writeText(url);
    toast("Link copied.");
  } catch {
    // A viewer on a private HTTP address often has no clipboard permission.
    const input = h("input", { value: url, readonly: true, "aria-label": "Link to this day" });
    inform("Copy the link to this day", input);
    input.select();
  }
}

function controls(data, ctx) {
  const { date } = data;
  const picker = h("input", { type: "date", id: "day-picker", "aria-label": "Choose a day", value: date, required: true, min: "0002-01-01", max: "9998-12-31" });
  const form = h("form", { class: "acts", on: { submit(event) {
    event.preventDefault();
    const value = picker.value;
    picker.value = date;
    ctx.go(at(value));
  } } }, picker, h("button", { class: "btn small" }, "Go"));
  return h("div", { class: "acts day-controls" },
    anchor("Previous day", at(move(date, -1)), { cls: "btn small" }),
    form, anchor("Next day", at(move(date, 1)), { cls: "btn small" }),
    button("Copy link", () => share(date), { cls: "small" }),
    button("Print", () => window.print(), { cls: "small" }));
}

function calendar({ date, calendar: recorded }) {
  const first = date.slice(0, 8) + "01";
  const offset = (new Date(first).getUTCDay() + 6) % 7;
  const title = new Date(first).toLocaleDateString("en-GB", { month: "long", year: "numeric", timeZone: "UTC" });
  const last = move(first, 32).slice(0, 8) + "01";
  const days = [];
  for (let day = first; day < last; day = move(day, 1)) {
    const has = recorded.includes(day);
    days.push(h("a", {
      href: at(day), id: `date-${day}`, class: has && "recorded", "aria-current": day === date && "date",
      "aria-label": `${calendarDate(day, "long")}${has ? ", in archive" : ""}`,
      style: day === first && { "grid-column": String(offset + 1) },
    }, Number(day.slice(-2))));
  }
  return h("nav", { class: "card day-calendar", "aria-label": "Calendar" },
    h("div", { class: "acts" },
      anchor("‹", at(move(first, -1)), { aria: "Previous month", cls: "btn small" }),
      h("h2", {}, title), anchor("›", at(last), { aria: "Next month", cls: "btn small" })),
    h("div", { class: "day-month num" },
      [..."MTWTFSS"].map((d) => h("span", { "aria-hidden": true }, d)), days),
    sub("Underlined dates are in the archive."));
}

function lead(data) {
  const { date, page } = data;
  const title = h("h2", {}, calendarDate(date));
  if (!page) return h("section", { class: "card day-lead" }, title,
    h("p", {}, data.state === "pending" ? "The worker is preparing this day."
      : data.loading ? "No recording for this day has been loaded yet." : "No recording for this day."),
    sub(text("Check the recording timeline", recordings(data))));
  const { counts: number, seconds, first, channels } = page;
  const total = Object.values(first).reduce((n, part) => n + part.total, 0);
  const heard = (kind) => text(items(number[kind], kind), search(data, { kind }));
  const top = channels.find((r) => r.normal !== null && r.rate > r.normal);
  const duration = seconds ? `The receivers recorded for ${length(seconds)} in all.` : "The recording time is unknown.";
  return h("section", { class: "card day-lead" }, title,
    h("p", {}, duration, " The archive holds ", heard("call"), ", ", heard("message"), " and ", heard("signal"), ". ",
      total > 0 && `There ${total === 1 ? "was" : "were"} ${items(total, "first sighting")}. `,
      top && [text(mhz(top.hz), channelLink(data, top)), ` had ${rate(top.rate)} receptions per recorded hour, up from ${rate(top.normal)}.`]),
    sub("These counts include every reception. Search groups matching tunings in each recording into one result."),
    sub(text(items(number.frame, "frame"), search(data, { kind: "frame", routine: "yes" })), " counted separately. ",
      text(items(page.recordings, "recording"), recordings(data)), " · Updated ", full(data.built)));
}

function firsts(data) {
  const labels = { talkgroup: "Talkgroups", device: "Devices", protocol: "Protocols", unknown: "Unknown groups" };
  const row = (kind, one) => {
    if (kind === "unknown") return h("span", {},
      text(one.hz ? mhz(one.hz) : "Group", link("unknown", { filters: { group: one.group } })), " at ",
      text(time(one.t), link("day", { filters: { date: data.date }, item: one })));
    if (kind === "protocol") return text(one.value, search(data, { type: one.value, routine: "yes" }));
    return text(`${one.value} · ${schemeName(one.scheme)}`, search(data, { id: one.id, role: kind === "talkgroup" ? "group" : "device", routine: "yes" }));
  };
  return card("First seen in the archive", h("dl", { class: "day-first" },
    Object.entries(labels).map(([kind, label]) => {
      const { total, items: list } = data.page.first[kind];
      return h("div", {}, h("dt", {}, label, total > 0 && ` (${count(total)})`),
        h("dd", {}, total ? list.map((one) => row(kind, one)) : "None",
          total > list.length && sub(`First ${list.length} shown`)));
    })),
  sub("First in the recordings loaded so far. A new band or a gap in coverage can explain a first sighting."));
}

const channelLink = (data, row) => search(data, { freq: row.hz, kind: ["call", "message", "signal"] });

function channels(data) {
  const rows = data.page.channels;
  const table = h("table", { class: "num", "aria-label": "Busiest channels" },
    h("thead", {}, h("tr", {}, ["Channel", "Heard", "Recorded", "Per hour", "Usual / h", "Earlier cover"].map((t) => h("th", { scope: "col" }, t)))),
    h("tbody", {}, rows.map((r) => h("tr", {},
      h("th", { scope: "row" }, text(mhz(r.hz), channelLink(data, r))),
      h("td", {}, count(r.items)), h("td", {}, r.seconds ? length(r.seconds) : "Unknown"),
      h("td", {}, r.rate === null ? "Unknown" : rate(r.rate)),
      h("td", {}, r.normal === null ? "Too little data" : rate(r.normal)),
        h("td", {}, r.past_seconds ? `${length(r.past_seconds)} on ${items(r.past_days, "day")}` : r.past ? "Unknown" : "Not recorded")))));
  return card("Busiest channels",
    rows.length ? h("div", { class: "scroll day-table" }, table) : h("p", {}, "No calls, messages or signals in these recordings."),
    rows.length > 0 && sub(rows[0].total > rows.length && `First ${rows.length} of ${count(rows[0].total)}. `,
      `Rates count receptions, including copies, per recorded hour on that frequency. Usual covers the previous ${data.history} days. It needs at least an hour over two or more days. Overlaps count once and gaps add no time.`));
}

function conversation(data, one) {
  const { seconds, speakers, calls, hz, t } = one;
  const label = `${time(t)} · ${mhz(hz)}`;
  return h("li", {},
    h("div", {}, text(label, link("day", { filters: { date: data.date }, item: one })),
      sub([seconds ? length(seconds) : "Length unknown", items(calls, "call"),
        speakers ? items(speakers, "speaker") : "Speakers unknown",
        one.longest && "Longest", one.most && "Most speakers"].filter(Boolean).join(" · "))),
    playButton(one, label));
}

function listen(data, ctx) {
  const matches = h("div", { role: "region", "aria-label": "Matching conversations", "aria-live": "polite" });
  const list = (rows) => h("ul", { class: "plain" }, rows.map((one) => conversation(data, one)));
  let request = 0;
  async function find(event) {
    event.preventDefault();
    const id = ++request;
    const words = new FormData(event.target).get("words").trim();
    if (!words) return matches.replaceChildren();
    matches.replaceChildren("Looking in transcripts…");
    try {
      const result = await get("/day", { date: data.date, words }, ctx.signal);
      if (id !== request || ctx.signal.aborted) return;
      const rows = result.page?.matches;
      matches.replaceChildren(h("h3", {}, `Calls containing “${words}”`),
        rows?.length ? list(rows) : sub(rows ? "No matches in the indexed transcripts." : "The day is being updated. Try again shortly."));
    } catch (error) {
      if (id === request && !ctx.signal.aborted) matches.replaceChildren(note(error.message));
    }
  }
  return card("Conversations with sound",
    data.page.conversations.length ? [
      list(data.page.conversations),
      sub("Up to five picks by length and number of speakers. Counts cover calls with sound on this day. Play opens the whole conversation."),
      h("form", { class: "controls", on: { submit: find } },
        field("Words in calls", { type: "search", name: "words", maxlength: 80, placeholder: "All these words" }),
        h("button", { class: "btn small" }, "Find in transcripts")),
      matches,
    ] : sub("No calls with stored sound were found."));
}

function topics(data) {
  const { counts, pictures, devices } = data.page;
  return card("Reports and pictures",
    h("h3", {}, "Positions"),
    text(items(counts.positions, "checked report"), search(data, { has: "position" })), " · ",
    text("Map", link("map", { filters: { from: data.from, to: data.to } })),
    h("h3", {}, `Satellite pictures (${count(pictures[0]?.total || 0)})`),
    pictures.length ? h("ul", { class: "plain" }, pictures.map(({ key, rec, source }, index) =>
      h("li", {}, text(`${source} · run ${index + 1}`, link("pictures", { filters: { key, recording: rec } }))))) : sub("No checked pictures."),
    pictures[0]?.total > pictures.length && sub("First four runs shown."),
    h("h3", {}, `Sensors and other devices (${count(devices[0]?.total || 0)})`),
    devices.length ? h("ul", { class: "plain" }, devices.map(({ id, value, scheme, reports }) =>
      h("li", {}, text(value, search(data, { id, role: "device", routine: "yes" })),
        h("span", { class: "num" }, items(reports, "report")), sub(schemeName(scheme))))) : sub("No devices reported."),
    devices[0]?.total > devices.length && sub("Five busiest shown."));
}

function coverage(data) {
  const { bands, incomplete, absent } = data.page;
  return card("What was recorded",
    sub("Time by recorded band. Overlapping recordings count once in each band. Gaps tell us nothing about activity."),
    incomplete > 0 && note(items(incomplete, "recording"), " with incomplete coverage details."),
    h("ul", { class: "plain num" }, bands.map(({ low, high, seconds, heard }) => h("li", {},
      text(`${mhz(low)} to ${mhz(high)}`, search(data, { freq: `${low}..${high}`, routine: "yes" })),
      h("span", {}, length(seconds)), heard === 0 && sub("No items found")))),
    bands[0]?.total > bands.length && sub(`Longest ${bands.length} of ${count(bands[0].total)} bands shown.`),
    absent.length > 0 && h("details", {}, h("summary", {}, `No measured cover (${items(absent[0].total, "band")})`),
      sub(`These bands had recording time in the previous ${data.history} days. No part has known recording time on this day. Up to six shown.`),
      h("ul", { class: "plain" }, absent.map(({ low, high, seconds }) => h("li", {},
        `${mhz(low)} to ${mhz(high)}`, sub(`${length(seconds)} previously`))))),
    text("Open recording timeline", recordings(data)));
}

function draw(output, data, ctx) {
  const { page } = data;
  output.replaceChildren(
    controls(data, ctx),
    ...(data.loading ? [note("The archive is still being updated. Counts and first sightings may change. ", button("Refresh", ctx.reload, { cls: "small" }))] : []),
    h("div", { class: "day-layout" },
      h("div", {}, lead(data), page && [firsts(data), channels(data), listen(data, ctx)]),
      h("div", {}, calendar(data), page && [topics(data), coverage(data)])));
}

async function render(view, ctx) {
  const output = h("div", { class: "day-report" }, message("loading"));
  view.append(...ctx.head("Midnight to midnight in London. Times on individual items use the clock above.",
    anchor("Latest day", link("day"), { cls: "btn small" })), output);
  let date = ctx.filters.date?.[0];
  async function open(attempt) {
    try {
      const data = await get("/day", { date }, ctx.signal);
      if (ctx.signal.aborted) return;
      date = data.date;
      rememberFilters(ctx, { date });
      if (!attempt || data.state !== "pending") redraw(() => draw(output, data, ctx));
      if (data.state === "pending") {
        if (attempt < 12) {
          const timer = setTimeout(() => open(attempt + 1), 2500);
          ctx.signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
        } else output.append(button("Check again", ctx.reload));
      }
    } catch (error) {
      if (!ctx.signal.aborted) output.replaceChildren(message("error", {
        text: error.message, actions: [button("Try again", ctx.reload), anchor("Latest day", link("day"))],
      }));
    }
  }
  await open(0);
}

export default { title: "Daily summary", styles: true, render };
