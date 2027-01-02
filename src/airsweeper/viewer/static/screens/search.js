// Search: one box, the filters beside it, and the shared result list.
import { change, link, parse } from "../core/address.js";
import { get } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { savedViews } from "../core/palette.js";
import { h } from "../core/dom.js";
import { saveSearch } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count } from "../core/format.js";
import { roleName, schemeName } from "../core/names.js";
import { askMeaning, gaps, meaning } from "../core/meaning.js";
import { anchor, button, check, choice, field, FieldError, fieldErrors, PROTECTION_LABELS } from "../core/parts.js";
import { firstPage, HAS, kindCount, KINDS, megahertz, question, resultList, STATES } from "../core/results.js";
import { keep as saveSettings, settings } from "../core/settings.js";
import { dateOf, day, moment, moments, time, zone, zoneLabel } from "../core/time.js";
import { completeQuery } from "../core/search-complete.js";
import { groupedBy, GROUPS } from "./search/groups.js";

const HOUR = 3600e3;
const SHOWN = 9; // choices of one filter before "More"
const SCOPES = [["decoded", "Calls and Messages"], ["unknown", "Unknown signals"], ["frames", "Routine frames"], ["all", "All"]];
const DECODED = ["call", "message"];
// Only used when the viewer behind these assets predates the reference-bands endpoint.
const LEGACY_BANDS = [["Airband", "117975000..137000000"], ["2 m", "144000000..146000000"],
  ["70 cm", "430000000..440000000"], ["PMR446", "446000000..446200000"]];
const MODES = { exact: "Finds the words as typed.", fuzzy: "Also finds small spelling differences.", meaning: "Search sends new query words to the configured server. Filters stay here." };

const views = new WeakMap(); // what leave() and resume() need, by view
let handed; // the first page that was asked for before the address changed: {href, reply}

const stamp = (ms) => new Date(ms).toISOString();
const one = (filters, name) => filters[name]?.[0] ?? "";
const includesFrames = (filters) => ["yes", "true"].includes(one(filters, "routine"));

// No hidden filter on an existing query. A detail can open and close without changing its list.
const bare = ({ filters, sort, tab }) => !Object.keys(filters).length && !sort && !tab;
const effective = (address) => bare(address) ? { kind: DECODED } : address.filters;

function scopeOf(filters) {
  const kinds = filters.kind || [];
  if (kinds.length === 2 && DECODED.every((kind) => kinds.includes(kind))) return "decoded";
  if (kinds.length === 1 && kinds[0] === "signal" && filters.type?.length === 1 && filters.type[0] === "unknown") return "unknown";
  if (kinds.length === 1 && kinds[0] === "frame") return "frames";
  if (!kinds.length && includesFrames(filters)) return "all";
}

function scopeFilters(filters, scope) {
  // Only the scope controls are replaced. Typed words, alternatives and exclusions stay as typed.
  const { kind, routine, ...next } = filters;
  if (scopeOf(filters) === "unknown") delete next.type;
  if (scope === "unknown") return { ...next, kind: ["signal"], type: ["unknown"] };
  if (scope === "frames") return { ...next, kind: ["frame"] };
  if (scope === "decoded") return { ...next, kind: DECODED };
  return { ...next, routine: ["yes"] };
}

function scopes(filters, open) {
  const active = scopeOf(filters);
  const buttons = SCOPES.map(([scope, label]) =>
    button(label, () => open((now) => scopeFilters(now, scope), false, true), { pressed: scope === active }));
  const tabStop = (index) => buttons.forEach((control, i) => { control.tabIndex = index === i ? 0 : -1; });
  tabStop(Math.max(0, SCOPES.findIndex(([scope]) => scope === active)));
  return h("div", { class: "acts search-scopes", role: "group", "aria-label": "Search scope",
    "aria-description": "Use Left and Right to move and Enter or Space to choose.", on: {
      focusin: ({ target }) => tabStop(buttons.indexOf(target)),
      keydown(event) {
        const at = buttons.indexOf(event.target);
        const next = { __proto__: null, ArrowLeft: at - 1, ArrowRight: at + 1, Home: 0, End: buttons.length - 1 }[event.key];
        if (at < 0 || next === undefined || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey || event.isComposing) return;
        event.preventDefault();
        buttons[(next + buttons.length) % buttons.length].focus();
      },
    } }, buttons);
}

function yesterdayEvening() {
  const midnight = day(dateOf(Date.now()))[0];
  return { from: stamp(moment(`${dateOf(midnight - 1)}T18:00`)), to: stamp(midnight) };
}

/** A time as the date and time boxes of a browser write it. */
const local = (t) => (t && !Number.isNaN(Date.parse(t)) ? `${dateOf(t)}T${time(t).slice(0, 5)}` : "");

function askTimes(filters, open) {
  const now = { from: one(filters, "from"), to: one(filters, "to") };
  // An hour that the clock shows twice counts as a whole: from its first start to its last end.
  const read = (name, text, pick) => {
    if (!text) return "";
    if (text === local(now[name])) return now[name]; // untouched, so also its seconds stay
    return stamp(pick(moments(text)) ?? moment(text));
  };
  edit({
    title: "Choose a time range",
    body: [
      field(`From (${zoneLabel()} time)`, { name: "from", type: "datetime-local", value: local(now.from) }),
      field(`Before (${zoneLabel()} time)`, { name: "to", type: "datetime-local", value: local(now.to), hint: "Leave one empty for no limit on that side." }),
    ],
    save: "Search",
    onSave({ from, to }) {
      const next = { from: read("from", from, (all) => all[0]), to: read("to", to, (all) => all.at(-1)) };
      if (next.from && next.to && Date.parse(next.from) >= Date.parse(next.to)) {
        throw new FieldError("The start must be before the end.", "from", "to");
      }
      open((now_) => ({ ...now_, ...next }));
    },
  });
}

/** Tick boxes for one filter. list holds [value, label]. What is chosen is always among them. */
export function ticks(legend, name, list, filters, open, totals) {
  const chosen = filters[name] || [];
  const every = [...list, ...chosen.filter((value) => !list.some(([v]) => v === value)).map((value) => [value, value])];
  const box = ([value, label]) => {
    const events = totals && count(totals.get(value) ?? 0);
    return check(label, {
      checked: chosen.includes(value), id: `f-${name}-${value}`, count: events,
      "aria-label": events && label, "aria-description": events && `${events} recorded ${events === "1" ? "item" : "items"} before filters`,
      on: { change: ({ target }) => open((now) => ({ ...now, [name]: [...(now[name] || []).filter((v) => v !== value), ...(target.checked ? [value] : [])] })) },
    });
  };
  const first = every.filter(([value], i) => i < SHOWN || chosen.includes(value));
  const others = every.filter((entry) => !first.includes(entry));
  return h("fieldset", {}, h("legend", {}, legend), first.map(box),
    others.length > 0 && h("details", {}, h("summary", { class: "small" }, `${others.length} more`), others.map(box)));
}

let choices; // the types and receivers there are. Asked once, and again after a failure

function readChoices() {
  choices ??= get("/search/choices").catch((error) => {
    choices = undefined;
    throw error;
  });
  return choices;
}

/** Load types and receivers, with counts if the search copy has them, after the rows. */
function lists(filters, open, answered) {
  const box = h("div");
  const draw = (summary, problem) => {
    const { types = [], receivers = [], kinds = [], checks = [] } = summary || {};
    const hasCounts = summary?.kinds !== undefined;
    const names = (rows, name) => rows.filter((row) => row[name]).map((row) => [row[name], row.title || row[name]]);
    const totals = (rows, key) => hasCounts ? new Map(rows.map((row) => [row[key], row.events])) : undefined;
    // Unknown signals are a kind already. An address can still choose that type.
    const known = types.filter(({ type }) => type !== "unknown" || filters.type?.includes(type));
    redraw(() => box.replaceChildren(
      ...(hasCounts ? [h("p", { class: "quiet small" }, "Counts show recorded items before filters.")] : []),
      ticks("Kind", "kind", Object.entries(KINDS), filters, open, totals(kinds, "kind")),
      ticks("Check", "check", Object.entries(STATES), filters, open, totals(checks, "checked")),
      ticks("Protection", "protection", Object.entries(PROTECTION_LABELS), filters, open),
      ticks("Type", "type", names(known, "type"), filters, open, totals(types, "type")),
      ticks("Receiver", "receiver", names(receivers, "receiver"), filters, open, totals(receivers, "receiver")),
      ...(problem ? [h("p", { class: "quiet small" }, "Types and receivers did not load. ", button("Load them", load, { cls: "link" }))] : [])));
  };
  async function load() {
    try {
      draw(await readChoices());
    } catch (error) {
      if (error.retry === undefined) console.error(error);
      draw(undefined, true);
    }
  }
  draw();
  answered.then(load);
  return box;
}

function strength(filters, open) {
  const now = one(filters, "snr");
  const value = /^(\d+)\.\.$/.exec(now)?.[1] ?? 0;
  const shown = h("output", {}, now && !value ? "As in the filter above" : `${value} dB`);
  return h("fieldset", {}, h("legend", {}, "Strength at least"),
    h("input", {
      type: "range", id: "f-snr", min: 0, max: 40, step: 5, value, "aria-label": "Strength at least, in dB",
      on: {
        input: (event) => (shown.textContent = `${event.target.value} dB`),
        change: ({ target }) => open((now) => ({ ...now, snr: Number(target.value) ? `${target.value}..` : "" })),
      },
    }), shown);
}

let reference;

function bandPresets(value, open) {
  const target = h("div", { class: "band-presets" });
  const draw = (bands) => {
    if (!bands.length) return;
    const names = new Map();
    for (const [name] of bands) names.set(name, 1 + (names.get(name) || 0));
    const options = bands.map(([label, range]) => [range, names.get(label) === 1 ? label :
      `${label} (${range.split("..").map((hz) => Number(hz) / 1e6).join(" to ")} MHz)`]);
    redraw(() => target.replaceChildren(field("Band preset", { id: "f-band-preset", value,
      options: [["", "No band preset"], ...options], on: { change: ({ target }) => open((now) => ({ ...now, freq: target.value })) } })));
  };
  async function load() {
    try {
      reference ??= get("/bands", { low: 0, high: 999999999999999 }).then(({ bands }) =>
        bands.map(({ name, low_hz, high_hz }) => [name, `${low_hz}..${high_hz}`])).catch((error) => {
        if (error.status === 404) return LEGACY_BANDS;
        reference = undefined;
        throw error;
      });
      draw(await reference);
    } catch {
      redraw(() => target.replaceChildren(h("p", { class: "quiet small" }, "Band presets did not load. ", button("Load bands", load, { cls: "link" }))));
    }
  }
  load();
  return target;
}

export function band(filters, open, quick = false) {
  const value = filters.freq?.length === 1 ? filters.freq[0] : "";
  // Equal edges are stored as one channel. Keep both when the next edit changes just one edge.
  const exact = /^(\d+)(?:~0)?$/.exec(value)?.[1];
  const [, low = exact, high = exact] = /^(\d*)\.\.(\d*)$/.exec(value) || [];
  const shown = (hertz) => (hertz ? hertz / 1e6 : "");
  const problem = h("p", { class: "problem", role: "alert" });
  const errors = fieldErrors(problem);
  const edge = (name, label, value) =>
    h("input", { name, id: `f-${name}`, inputmode: "decimal", placeholder: label, "aria-label": `${label}, in MHz`, autocomplete: "off", value: shown(value) });
  const start = edge("low", "From", low), end = edge("high", "Below", high);
  const submit = (event) => {
    event.preventDefault();
    errors.clear();
    const values = [];
    for (const input of [start, end]) {
      const text = input.value.trim();
      try {
        values.push(text ? megahertz(text) : "");
      } catch (error) {
        return errors.show(error.message, input);
      }
    }
    const [from, to] = values;
    if (from !== "" && to !== "" && from > to) return errors.show("The first frequency must be the lower one.", start, end);
    open((now) => ({ ...now, freq: from === to ? String(from) : `${from}..${to}` }));
  };
  return h("form", { on: { submit, input: errors.edited } }, h("fieldset", {}, h("legend", {}, "Frequency (MHz)"),
    h("div", { class: "pair" }, start, end, h("button", { class: "btn small", id: "f-band" }, "Set")),
    h("span", { class: "quiet small" }, "For one channel, enter the same frequency in both boxes."),
    quick && bandPresets(value, open), problem));
}

function tags(open) {
  const submit = (event) => {
    event.preventDefault();
    const name = new FormData(event.target).get("tag").trim();
    if (name) open((now) => ({ ...now, tag: [...new Set([...(now.tag || []), name])] }));
  };
  return h("form", { on: { submit } }, h("fieldset", {}, h("legend", {}, "Tag"),
    h("div", { class: "pair" }, h("input", { name: "tag", id: "f-tag", "aria-label": "Name of a tag", autocomplete: "off" }), h("button", { class: "btn small", id: "f-tag-add" }, "Add"))));
}

export function times(filters, open, extra = []) {
  const last = (hours) => () => open((now) => ({ ...now, from: stamp(Date.now() - hours * HOUR), to: "" }));
  return h("fieldset", {}, h("legend", {}, "Time"),
    h("div", { class: "presets" },
      extra,
      button("Yesterday evening (18:00 to midnight)", () => open((now) => ({ ...now, ...yesterdayEvening() })), { cls: "small", aria: "Yesterday evening, 18:00 to midnight" }),
      button("Last 24 hours", last(24), { cls: "small" }),
      button("Last 7 days", last(24 * 7), { cls: "small" }),
      button("Choose a time range", () => askTimes(filters, open), { cls: "small" })));
}

/** Look for recorded coverage between 18:00 and 08:00 in the viewer's zone, as Home does. */
async function recordedNight(signal) {
  const last = dateOf(day(dateOf(Date.now()))[0] - 1);
  const { night } = await get("/recordings/latest-night", { last, zone: zone() }, signal);
  if (!night) return;
  // The lookup rounds the local night out to whole UTC hours, including in half-hour zones.
  const morning = dateOf(day(night)[1]);
  return {
    from: stamp(Math.floor(moment(`${night}T18:00`) / HOUR) * HOUR),
    to: stamp(Math.ceil(moment(`${morning}T08:00`) / HOUR) * HOUR),
  };
}

/** The identities that the words mean. One number on two systems is two, and each can be taken alone. */
function identities(filters, open) {
  const box = h("div");
  let done; // the reply whose identities are here. One that was stopped or failed is asked for again
  async function load(reply, signal) {
    if (done === reply) return;
    const { also_identities: also, filter } = reply;
    const parts = [];
    let failed = false;
    if (also.length) {
      parts.push(h("fieldset", {}, h("legend", {}, "Also an identity"),
        also.map((id) => button(`${name(id)} on ${system(id)}`, () => open(() => ({ id: [id] })), { cls: "link", aria: `Search for the identity ${name(id)} on ${system(id)}` }))));
    }
    if (filter.words || filter.identities) {
      try {
        const found = await get("/search/identities", question(one(filters, "mode") === "meaning" ? { ...filters, mode: "exact" } : filters), signal);
        const all = found.identities;
        if (all.length) parts.push(h("fieldset", {}, h("legend", {}, all.length > 1 ? "Identities with this name" : "Identity"), all.map((who) => person(who, all.length > 1)),
          found.more && h("p", { class: "quiet small" }, "There are more."),
          found.state === "stale" && h("p", { class: "quiet small" }, "These numbers are still being brought up to date.")));
      } catch (error) {
        if (signal.aborted) return;
        if (error.retry === undefined) console.error(error);
        failed = true;
        parts.push(h("p", { class: "quiet small" }, "The identities did not load. "), button("Load the identities", () => load(reply, signal), { cls: "link" }));
      }
    }
    if (signal.aborted) return;
    if (!failed) done = reply;
    redraw(() => box.replaceChildren(...parts));
  }
  const name = (id) => decodeURIComponent(id.split(":")[2]);
  const system = (id) => schemeName(decodeURIComponent(id.split(":")[0]));
  const person = (who, several) => {
    const roles = Map.groupBy(who.uses, (use) => use.role);
    const chosen = filters.id?.includes(who.id);
    return h("div", { class: "who" }, h("b", {}, who.name ? `${who.name} (${who.value})` : who.value), h("span", { class: "quiet small" }, ` on ${schemeName(who.scheme)}`),
      h("ul", { class: "small" }, [...roles].map(([role, uses]) => h("li", {}, `As ${roleName(role, who.scheme)}: ${uses.map((use) => kindCount(use.events, use.kind)).join(", ")}`))),
      anchor("All activity", link("identity", { filters: { id: who.id, from: filters.from, to: filters.to } }), { cls: "", aria: `All activity of ${who.value} on ${schemeName(who.scheme)}` }),
      several && !chosen && button("Only this one", () => open((now) => ({ ...now, id: [...(now.id || []), who.id] })), { cls: "link", aria: `Only ${who.value} on ${schemeName(who.scheme)}` }));
  };
  return { box, load };
}

function render(view, ctx) {
  const { filters } = ctx.address;
  const shownFilters = effective(ctx.address);
  const typed = (filters.q || []).join(" ").trim();
  let asking; // stops the request for a search that was not opened yet
  let intent; // repeat the same submit and history choices if the reader returns mid-request
  let night; // the pending preset lookup, if any
  let next = filters; // that search, or this one. A second quick change adds to it
  let state = "here"; // "asking" for a search that was not opened yet; "gone" when it was opened

  const problem = h("p", { class: "problem live-empty", id: "q-problem", role: "alert" });
  const box = h("input", {
    id: "q", name: "q", type: "search", value: typed, autocomplete: "off", spellcheck: "false", "aria-describedby": "q-problem",
    placeholder: "Words, names, IDs, 153.025 MHz, snr>=30, tag:weather",
  });
  const wrong = (error, sent) => {
    problem.textContent = error.message;
    box.setAttribute("aria-invalid", "true");
    if (!error.at || box.value.trim() !== sent) return;
    // The server counts whole characters, and the box counts halves of the rare ones.
    const all = Array.from(sent);
    const [start, end] = error.at.map((n) => box.value.indexOf(sent) + all.slice(0, n).join("").length);
    box.focus();
    box.setSelectionRange(start, end);
  };
  const right = () => {
    problem.textContent = "";
    box.removeAttribute("aria-invalid");
  };

  /**
   * Ask first and change the address when the answer is there. So a mistake in the text keeps the
   * results that are on the page. The search that runs now stops at once, and goes on only after a
   * mistake. update(filters) returns the new filters.
   */
  function open(update, submitted = false, keepBack = false) {
    stopNight();
    const wanted = update(next);
    // What was typed counts too, unless this very change is about the text.
    const q = String(wanted.q ?? "") === String(next.q ?? "") ? box.value.trim() : String(wanted.q ?? "");
    next = { ...wanted, q: q ? [q] : [] };
    intent = { submitted, keepBack };
    ask();
  }

  /** Ask for the first page of "next". */
  async function ask() {
    const { submitted, keepBack } = intent;
    asking?.abort();
    asking = new AbortController();
    const { signal } = asking;
    state = "asking";
    const q = one(next, "q");
    const href = link("search", { ...change(ctx.address, { item: undefined }), filters: next });
    const others = (given) => link("search", { filters: { ...given, q: "" } });
    right();
    list.pause();
    if (next.mode?.[0] === "meaning" || next.mode === "meaning") {
      // Hand over the request itself. An address can never authorise a send.
      if (submitted && q) handed = { href, reply: askMeaning(next, true) };
      state = "gone";
      ctx.go(href, { replace: !keepBack && !submitted && q === typed && href !== location.hash });
      return;
    }
    section.setAttribute("aria-busy", "true");
    let reply;
    try {
      reply = firstPage(effective(parse(href)), AbortSignal.any([signal, ctx.signal]), { path: "/search", sort: ctx.address.sort });
      await reply;
    } catch (error) {
      if (signal.aborted || ctx.signal.aborted) return;
      if (error.status === 400 && !error.suggest && others(next) === others(filters)) {
        next = filters;
        state = "here";
        section.removeAttribute("aria-busy");
        wrong(error, q);
        list.resume();
        return;
      }
      reply ??= Promise.reject(error);
    }
    if (signal.aborted || ctx.signal.aborted) return;
    handed = { href, reply };
    state = "gone";
    // Keep scope switches in history, but not each sidebar edit. The same address redraws.
    if (keepBack) redraw(() => ctx.go(href));
    else ctx.go(href, { replace: q === typed && href !== location.hash });
  }

  const mine = handed?.href === location.hash ? handed.reply : undefined;
  handed = undefined;
  mine?.catch(() => {}); // the list tells about it
  let settled;
  const answered = new Promise((done) => (settled = done));
  const who = identities(shownFilters, open);
  const warning = h("div", { role: "status" });
  const mode = one(filters, "mode") || "exact";
  const ranked = mode === "meaning";
  const group = GROUPS.find(([key]) => key === ctx.address.tab)?.[0] || "";
  const grouped = !ranked && group ? groupedBy(group, ctx.signal) : undefined;
  let collapse = false;
  const list = resultList(ctx, {
    fixed: bare(ctx.address) ? shownFilters : undefined,
    first: mine, open, of: ranked ? meaning(ctx) : undefined, grid: grouped?.grid,
    collapse: { enabled: () => collapse, windowSeconds: 5 },
    refused: (error) => wrong(error, typed),
    answered(reply, signal) {
      settled();
      who.load(reply, signal);
      if (!ranked && !reply.items.length && !reply.after && reply.filter.words) gaps(warning, reply.filter, signal);
    },
  });
  grouped?.watch(list.node);
  const section = h("section", { class: "search-results", "aria-label": "Results" }, warning,
    grouped && h("p", { class: "quiet small" }, "Only loaded items are grouped. Groups follow their first result in the chosen sort order."), list.node);
  section.classList.toggle("compact", Boolean(settings.compact));
  const density = check("Compact rows", { checked: settings.compact, on: { change({ target }) {
    section.classList.toggle("compact", target.checked);
    saveSettings({ compact: target.checked });
  } } });
  const order = ranked ? check("Hybrid ranking", { checked: one(filters, "hybrid") !== "no", on: {
    change: ({ target }) => open((now) => ({ ...now, hybrid: target.checked ? "" : "no" })),
  } }) : field("Sort by", { value: ctx.address.sort || "newest", options: [
    ["newest", "Newest"], ["oldest", "Oldest"], ["strongest", "Strongest"], ["frequency", "Frequency"], ["longest", "Longest"], ["shortest", "Shortest"],
  ], on: { change: ({ target }) => ctx.go(link("search", { ...ctx.address, filters: shownFilters, sort: target.value, item: undefined })) } });
  const submit = (event) => {
    event.preventDefault();
    open((now) => now, true);
  };
  const grouping = !ranked && field("Group loaded items", { id: "search-group", value: group, options: GROUPS, on: {
    change: ({ target }) => redraw(() => ctx.go(link("search", { ...ctx.address, filters: shownFilters, tab: target.value, item: undefined }))),
  } });
  const number = Object.entries(filters).filter(([name]) => !["q", "mode", "hybrid"].includes(name)).flatMap(([, list_]) => list_).length;
  const nightStatus = h("span", { class: "quiet small live-empty", role: "status" });
  const nightButton = button("Last recorded night", async () => {
    if (night) return;
    night = new AbortController();
    const signal = AbortSignal.any([ctx.signal, night.signal]);
    nightStatus.textContent = "Looking for a recorded night…";
    nightButton.setAttribute("aria-disabled", "true");
    let range;
    try {
      range = await recordedNight(signal);
      if (!signal.aborted && !range) nightStatus.textContent = "No recorded night was found.";
    } catch {
      if (!signal.aborted) nightStatus.textContent = "Could not find the last recorded night. Try again.";
    } finally {
      if (!signal.aborted) {
        night = undefined;
        nightButton.removeAttribute("aria-disabled");
      }
    }
    if (!signal.aborted && range) open((now) => ({ ...now, ...range }));
  }, { cls: "small" });
  function stopNight() {
    night?.abort();
    night = undefined;
    nightStatus.textContent = "";
    nightButton.removeAttribute("aria-disabled");
  }
  const extras = [
    button("Last hour", () => {
      const end = Date.now();
      open((now) => ({ ...now, from: stamp(end - HOUR), to: stamp(end) }));
    }, { cls: "small" }),
    button("Today", () => {
      const [from, to] = day(dateOf(Date.now())).map(stamp);
      open((now) => ({ ...now, from, to }));
    }, { cls: "small" }),
    nightButton, nightStatus,
  ];
  const narrow = matchMedia("(max-width: 900px)"); // as in search.css, where only then the filters can close
  const controls = () => [
    who.box,
    times(filters, open, extras),
    lists(filters, open, answered),
    ticks("Has", "has", Object.entries(HAS).map(([value, label]) => [value, value === "transcript" ? "Has transcript" : label]), filters, open),
    tags(open),
    strength(filters, open),
    band(filters, open, true),
    check("Include routine frames", {
      id: "f-routine", checked: includesFrames(filters),
      on: { change: ({ target }) => open((now) => ({ ...now, routine: target.checked ? "yes" : "" })) },
    }),
    check("Collapse repeated bursts", {
      id: "f-collapse-bursts", checked: collapse,
      on: { change: ({ target }) => { collapse = target.checked; list.reload(); } },
    }),
  ];
  const summary = h("summary", {}, number ? `Filters (${number})` : "Filters");
  const choosing = h("details", { class: "filters", open: !narrow.matches }, summary, controls());
  // A wide window has no button for them, so there they are open. A box in use is never closed.
  narrow.addEventListener("change", () => {
    // A quick resize can leave focus on the summary, not a field being edited.
    const active = document.activeElement;
    choosing.open = !narrow.matches || (active !== summary && choosing.contains(active));
  }, { signal: ctx.signal });
  view.append(...ctx.head(undefined, h("div", { class: "acts" }, anchor("Create alert", link("alerts", { tab: "new", filters: shownFilters }), { icon: "bell" }),
    button("Saved views", savedViews), button("Save this search", () => saveSearch({ ...ctx.address, filters: shownFilters }), { icon: "plus" }))),
    h("form", { class: "sbox search-query", role: "search", on: { submit } },
      h("div", { class: "search-entry" }, h("label", { class: "sr", for: "q" }, "Search"), box, h("button", { class: "btn main" }, "Search")),
      scopes(shownFilters, open)),
    problem,
    h("div", { class: "sbar" },
      choice("How to match", [["exact", "Exact"], ["fuzzy", "Fuzzy"], ["meaning", "Meaning"]], mode, (value) => open((now) => ({ ...now, mode: value === "exact" ? "" : value, hybrid: value === "meaning" ? now.hybrid : "" }))),
      order, grouping, density,
      h("span", { class: "quiet small" }, MODES[mode]), anchor("Search coverage", link("coverage", { filters: shownFilters }), { cls: "" })),
    h("div", { class: "split" }, choosing, section));
  completeQuery(box, ctx.signal);

  views.set(view, {
    leave() {
      stopNight();
      asking?.abort();
      list.pause();
    },
    /** Everything goes on where it was, so the page is the same as for someone who never left. */
    resume() {
      if (state === "asking") {
        ask();
        return;
      }
      if (state === "gone") {
        // Another search was opened from here. This page is the one before it, in its boxes too.
        state = "here";
        next = filters;
        box.value = typed;
        section.removeAttribute("aria-busy");
        redraw(() => choosing.replaceChildren(summary, ...controls()));
      }
      list.resume();
    },
  });
}

export default {
  title: "Search",
  styles: true,
  render,
  leave: (view) => views.get(view)?.leave(),
  resume: (view) => views.get(view)?.resume(),
};
