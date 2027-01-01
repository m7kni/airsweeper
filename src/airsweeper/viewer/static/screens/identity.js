// Everything that one radio or device did, on one page: #/identity?id=dmr-radio::EX-101
//
// The address also holds the dates and the other filters of the list. The numbers at the top follow the
// dates only, and count up to the same marker as the list. A bare number, id=EX-101, leads to
// a choice between the systems that use it, and no id at all to the directory.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { heat } from "../core/chart.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { apply, askName, editEvents } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count } from "../core/format.js";
import { roleName, schemeName } from "../core/names.js";
import { anchor, button, exactIdentity, facts, field, note, tabs } from "../core/parts.js";
import { identityParts, kindCount, KINDS, many, resultList } from "../core/results.js";
import { message, region } from "../core/states.js";
import { beside } from "../core/suggestions.js";
import { full, zone, zoneLabel } from "../core/time.js";
import { times } from "./search.js";

const FEW = 20; // others in the table before "Show all"
const MOST = 1000;
const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const HOURS = Array.from({ length: 24 }, (_, hour) => `${String(hour).padStart(2, "0")}:00`);
const PARTS = {
  __proto__: null, text: "Texts", "text with position": "Texts with a position", position: "Positions",
  registration: "Registrations", status: "Status", reading: "Readings", control: "Control frames",
};
const views = new WeakMap(); // what leave() and resume() need, by view

const items = (n) => many(n, ["item", "items"]);
const called = ({ name, value }) => (name ? `${name} (${value})` : value);
const when = (t) => (t ? full(t) : "");

/** Dates stay when one page leads to another, so that the numbers still belong together. */
const page = (who, { from, to } = {}) => link("identity", { filters: { id: who.id, from, to } });

const sheet = (label, heads, rows) =>
  h("div", { class: "scroll card flush" }, h("table", { "aria-label": label },
    h("thead", {}, h("tr", {}, heads.map((text) => h("th", { scope: "col" }, text)))), h("tbody", {}, rows)));
const cells = (first, ...others) => h("tr", {}, h("th", { scope: "row" }, first), others.map((one) => h("td", {}, one)));

/** What it did, by kind and role. A kind also is a filter of the list below. */
function activity(found, open) {
  const roles = Object.keys(found.roles).sort();
  const line = (title, one) => cells(title, count(one.events), ...roles.map((role) => (one.roles[role] ? count(one.roles[role]) : "–")), when(one.first), when(one.last));
  const rows = found.kinds.flatMap((one) => {
    const label = KINDS[one.kind] || one.kind;
    const pick = open ? button(label, () => open((now) => ({ ...now, kind: [one.kind] })), { cls: "link", aria: `List only: ${label}` }) : label;
    const known = one.parts.filter((part) => PARTS[part.what]);
    return [line(pick, one), ...known.map((part) => line(h("span", { class: "part" }, PARTS[part.what]), part))];
  });
  const twice = Object.values(found.roles).reduce((sum, n) => sum + n, 0) > found.events;
  return [
    sheet("What it did", ["What", "Items", ...roles.map((role) => `As ${roleName(role, found.identity.scheme)}`), "First", "Last"], [...rows, line(h("b", {}, "All"), found)]),
    roles.length > 0 && h("details", {}, h("summary", {}, "Technical detail"), roles.map((role) =>
      h("div", {}, roleName(role, found.identity.scheme), ": ", h("code", {}, `role:${role}`)))),
    twice && h("p", { class: "quiet small" }, "Some items name it in two roles. So the roles add up to more than the items."),
  ];
}

function askEntity(identity, entity = null) {
  edit({
    title: "Group identities",
    body: field("Entity name", { name: "entity", value: entity || "", maxlength: 120,
      hint: "Use the same name on each radio or device at this station. Leave blank to unlink this one." }),
    onSave: ({ entity: value }) => apply({ kind: "entity", subject: identity.id, value, was: entity }),
  });
}

function station({ identity, entity, members, writable }, filters) {
  return h("div", { class: "acts" }, entity && h("strong", {}, `Entity: ${entity}`),
    members.filter((one) => one.id !== identity.id).map((one) =>
      anchor(`${schemeName(one.scheme)}: ${one.value}`, page(one, filters), { cls: "" })),
    writable && button(entity ? "Change entity" : "Group identities", () => askEntity(identity, entity), { cls: "small" }));
}

function company(found, filters, showAll) {
  if (!found.met_count) return h("p", { class: "quiet" }, "No item names it together with another.");
  const rows = found.met.map((one) => cells(
    anchor(called(one), page(one, filters), { cls: "" }), schemeName(one.scheme),
    found.identity.network || one.network ? items(one.events) :
      anchor(items(one.events), link("search", { filters: { id: [found.identity.id, one.id], routine: "yes", from: filters.from, to: filters.to } }), { cls: "", aria: `${items(one.events)} with ${called(one)} on ${schemeName(one.scheme)}` }),
    Object.entries(one.kinds)
      .sort(([a, left], [b, right]) => right - left || a.localeCompare(b))
      .map(([kind, n]) => kindCount(n, kind)).join(", "), when(one.first), when(one.last)));
  const more = found.met_count > found.met.length;
  return [
    h("details", {}, h("summary", {}, "Who talks to whom"),
      h("ul", { "aria-label": "Direction of contact" }, found.met.map((one) => h("li", {},
        `${called(found.identity)} → ${called(one)}: ${count(one.sent)} sent, ${count(one.received)} received, ${count(one.undirected)} unknown direction`)))),
    sheet("Heard with", ["Who", "System", "Together", "Of these", "First together", "Last together"], rows),
    more && h("p", { class: "small" }, `The ${count(found.met.length)} most frequent of ${count(found.met_count)}. `,
      found.met.length < MOST && button(found.met_count > MOST ? `Show ${count(MOST)}` : "Show all", showAll, { cls: "link", name: "show all others" })),
  ];
}

/**
 * The numbers. They are asked for at once, and once more if the list turns out to have another
 * marker. A request goes on while another screen is open, so none has to be asked for again.
 */
function overview(ctx, open) {
  const { filters } = ctx.address;
  const box = h("div", { class: "numbers" });
  let marker; // that of the list
  let most = FEW;
  let run;
  let shown;

  function draw(found) {
    const { identity } = found;
    const hourly = `Items by weekday and hour (${zoneLabel()})`;
    const ordinary = found.events - found.routine;
    const dated = filters.from || filters.to;
    const parts = [
      h("p", { class: "sum" }, h("b", { id: "total" }, items(found.events)), found.events > 0 && `: ${count(ordinary)} ordinary and ${count(found.routine)} routine`, dated && " in the chosen time"),
      found.events > 0 && h("details", {}, h("summary", {}, "Why can the counts differ?"),
        h("p", {}, "The totals and tables count each stored record. The list groups matching tunings into one row per transmission in each recording. Open a row to see the other tunings."),
        h("p", {}, "Dates apply to every count. Other filters only change the list.")),
      found.state === "stale" && note("New recordings are still being read, so these numbers are too low. ", button("Count again", () => ask(), { cls: "link" })),
      facts([["Name", h("span", { class: "acts" }, h("span", {}, identity.name || "No name given"),
        found.writable && button(identity.name ? "Rename" : "Name this identity", () => askName(identity), { cls: "link", name: "Set identity name" }))],
      ["First heard", when(found.first)], ["Last heard", when(found.last)]]),
      station(found, filters),
      !identity.network && beside({ identities: [identity] }, ctx),
      found.same_number.length > 0 && h("p", { class: "same" }, "The same number on another system is counted apart: ",
        found.same_number.flatMap((one, i) => [i > 0 && ", ", anchor(`${called(one)} on ${schemeName(one.scheme)}`, page(one, filters), { cls: "" })]), "."),
      found.events > 0 && [
        h("section", { class: "card" }, h("h2", {}, hourly), heat({ label: hourly, columns: HOURS, x: "Day",
          rows: found.hourly.map((values, day) => ({ label: WEEKDAYS[day], values })) })),
        h("h2", {}, "What it did"), activity(found, open), h("h2", {}, "Heard with"), company(found, filters, () => { most = MOST; ask(); })],
    ];
    redraw(() => box.replaceChildren(...parts.flat(Infinity).filter(Boolean)));
  }

  async function ask() {
    run?.abort();
    run = new AbortController();
    const signal = AbortSignal.any([run.signal, ctx.signal]);
    box.setAttribute("aria-busy", "true");
    if (!shown) redraw(() => box.replaceChildren(message("loading", { title: "Counting" })));
    const { id, from, to } = filters;
    try {
      let found;
      do found = await get("/identities/one", { id, from, to, most, marker, zone: zone() }, signal);
      while (marker && found.marker !== marker); // the list came meanwhile
      if (signal.aborted) return;
      shown = found;
      draw(found);
    } catch (error) {
      if (signal.aborted) return;
      if (error.retry === undefined) console.error(error);
      // After a restart of the viewer the list offers to load again, and brings a new marker.
      if (error.code === "list_expired") marker = undefined;
      shown = undefined;
      const again = error.status === 400 ? [] : [button("Count again", () => ask(), { cls: "main" })];
      redraw(() => box.replaceChildren(message("error", { title: "The numbers did not load", text: error.retry === undefined ? undefined : error.message, actions: again })));
    }
    run = undefined;
    box.removeAttribute("aria-busy");
  }

  editEvents.addEventListener("edited", ask, { signal: ctx.signal });
  return {
    box,
    ask,
    /** The list has its first page. A request that is under way sees the marker when it returns. */
    follow(reply) {
      marker = reply.marker;
      if (!run && shown?.marker !== marker) ask();
    },
  };
}

function one(view, ctx, id, who) {
  const { filters } = ctx.address;
  const open = (update) => ctx.go(link("identity", { ...ctx.address, item: undefined, filters: { ...update(filters), id } }), { replace: true });
  const numbers = overview(ctx, who.network ? null : open);
  const list = who.network ? null : resultList(ctx, { fixed: { id }, open, answered: numbers.follow });
  const dates = h("div", { class: "dates" }, times(filters, open),
    (filters.from || filters.to) && button("All times", () => open((now) => ({ ...now, from: [], to: [] })), { cls: "small" }));
  view.append(...ctx.head(),
    h("div", { class: "card" }, h("h2", { id: "who" }, who.value),
      facts([["System", schemeName(who.scheme)], ["Network", who.network || "Not known. Different networks can share this number."]]),
      h("div", { class: "acts" }, !who.network && anchor("View on Map", link("map", { filters: { id, from: filters.from, to: filters.to } }), { cls: "btn small", icon: "map" }),
        h("details", {}, h("summary", {}, "Technical detail"), exactIdentity(id, who.scheme)))),
    dates, numbers.box, h("h2", {}, "Matching items"), list?.node || note("Search does not yet list items for a specific network."));
  if (who.scheme.endsWith("-group")) view.querySelector("h1").textContent = schemeName(who.scheme);
  if (list) views.set(view, list);
  numbers.ask();
}

/** The identities that have a name, or those with one number. */
function several(ctx, value) {
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: async (signal) => {
      const found = await get("/identities", { value }, signal);
      if (found.identities.length) return { found }; // it has a "state" of its own
      return { state: "empty", ...(value
        ? { title: "Nothing with this number", text: `No item names ${value}.` }
        : { title: "No names yet", text: "Radios and devices that you name are listed here." }) };
    },
    show: ({ found }) => [
      found.state === "stale" && note("New recordings are still being read, so these numbers are too low."),
      sheet(value ? "Systems with this number" : "Names", ["Who", "System", "Items", "First", "Last"], found.identities.map((who) =>
        cells(anchor(called(who), page(who, ctx.address.filters), { cls: "" }), schemeName(who.scheme), count(who.events), when(who.first), when(who.last)))),
      found.more && h("p", { class: "quiet small" }, "There are more."),
    ],
  });
  editEvents.addEventListener("edited", part.reload, { signal: ctx.signal });
  part.reload();
  return part.node;
}

const DIRECTORY_TABS = [["all", "All identities"], ["named", "Named"], ["entities", "Entities"], ["pairs", "Who talks to whom"]];
const PAGE_SIZE = 50;
const sortOptions = [["events", "Most activity"], ["first", "First seen"], ["last", "Last seen"]];
const filterNames = ["scheme", "role", "named", "q"];
const atMidnight = (day) => day && `${day}T00:00Z`;

function observed(ctx, tab, here) {
  const pairs = tab === "pairs";
  const filters = Object.fromEntries(Object.entries(ctx.filters).map(([key, values]) => [key, values[0]]));
  const { start, end } = filters;
  const from = atMidnight(start), to = atMidnight(end);
  const order = ctx.address.sort || "events";
  const offset = Number(filters.offset) || 0;
  const query = pairs ? {} : Object.fromEntries(filterNames.map((key) => [key, filters[key]]));
  const controls = h("form", { class: "card acts", "aria-label": "Directory filters", on: { submit(event) {
    event.preventDefault();
    const { order: sort, ...asked } = Object.fromEntries(new FormData(event.currentTarget));
    ctx.go(here(tab, asked, sort));
  } } },
  !pairs && [field("Scheme", { name: "scheme", value: filters.scheme, maxlength: 120, placeholder: "e.g. dmr-radio" }),
    field("Role", { name: "role", value: filters.role, maxlength: 120, placeholder: "e.g. sender" }),
    field("Name status", { name: "named", value: filters.named, options: [["", "All names"], ["yes", "Named"], ["no", "Unnamed"]] }),
    field("Search identities", { name: "q", value: filters.q, maxlength: 120, type: "search" })],
  field("From (UTC)", { name: "start", value: start, type: "date" }),
  field("Before (UTC)", { name: "end", value: end, type: "date" }),
  field("Sort by", { name: "order", value: order, options: pairs ? [...sortOptions, ["calls", "Most calls"]] : sortOptions }),
  h("button", { class: "btn main" }, "Apply"), anchor("Clear", here(tab), { cls: "btn link" }));
  const dates = { from, to };
  const whoLink = (who) => anchor(called(who), page(who, dates), { cls: "" });
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: (signal) => get(pairs ? "/summary/pairs" : "/summary/identities", {
      ...query, from: from || "0001-01-01T00:00Z", to: to || "9999-12-31T00:00Z", order, offset, limit: PAGE_SIZE,
    }, signal),
    show(data) {
      const rows = pairs ? data.pairs : data.identities;
      return [data.loading && note("Recordings are still being read. The directory may be incomplete."),
        rows.length ? (pairs
          ? sheet("Directed pairs", ["Sender", "Recipient", "Items", "Calls", "First", "Last"], rows.map((row) => cells(
            [whoLink(row.from), h("small", {}, ` (${row.from.scheme})`)], [whoLink(row.to), h("small", {}, ` (${row.to.scheme})`)],
            count(row.events), count(row.calls), when(row.first), when(row.last))))
          : sheet("Observed identities", ["Identity", "Scheme", "Roles", "Items", "First", "Last", "Actions"], rows.map((row) => {
            const who = row.identity;
            return cells(whoLink(who), who.scheme, [...new Set(row.uses.map((use) => use.role))].join(", "),
              count(row.events), when(row.first), when(row.last), data.writable && button(who.name ? "Rename" : "Name", () => askName(who), { cls: "small", aria: `Name ${who.value} (${who.scheme})` }));
          }))) : message("empty", { title: pairs ? "No directed pairs in this time" : "No observed identities match" }),
        (offset > 0 || data.more) && h("div", { class: "acts" },
          offset > 0 && anchor("Previous page", here(tab, { ...filters, offset: Math.max(0, offset - PAGE_SIZE) }, order)),
          data.more && anchor("Next page", here(tab, { ...filters, offset: offset + PAGE_SIZE }, order)))];
    },
  });
  editEvents.addEventListener("edited", part.reload, { signal: ctx.signal });
  part.reload();
  return [controls, part.node];
}

function entities(ctx) {
  const part = region({ ...ctx, address: { ...ctx.address, filters: {} } }, {
    load: (signal) => get("/identities/entities", {}, signal),
    show: ({ entities: groups, writable }) => groups.length ? sheet("Entities", ["Entity", "Members"], groups.map(({ name, members }) => cells(name,
      h("ul", { class: "plain" }, members.map((who) => h("li", { class: "acts" },
        anchor(`${called(who)} (${who.scheme})`, page(who), { cls: "" }), writable && button("Change group", () => askEntity(who, name),
          { cls: "small", aria: `Change group for ${who.value} (${who.scheme})` }))))))) :
      message("empty", { title: "No entities yet", text: "Open an identity and choose Group identities to add it to an entity." }),
  });
  editEvents.addEventListener("edited", part.reload, { signal: ctx.signal });
  part.reload();
  return part.node;
}

function directory(view, ctx) {
  const tab = DIRECTORY_TABS.some(([key]) => key === ctx.tab) ? ctx.tab : "all";
  const here = (pick, filters, sort) => link("identity", { tab: pick === "all" ? undefined : pick, filters, sort });
  view.append(...ctx.head(), tabs("Identity directory", DIRECTORY_TABS.map(([key, label]) => [label, here(key), tab === key])));
  view.querySelector("h1").textContent = "Identities";
  if (tab === "named") view.append(several(ctx));
  else if (tab === "entities") view.append(entities(ctx));
  else view.append(...observed(ctx, tab, here));
}

function render(view, ctx) {
  views.delete(view);
  const ids = ctx.address.filters.id || [];
  const who = ids.length === 1 && identityParts(ids[0]);
  if (who) one(view, ctx, ids[0], who);
  else if (ids.length > 1 || ids[0]?.includes(":")) view.append(...ctx.head(), message("empty", { title: "This address names no single identity", text: "Choose one in the search." }));
  else if (ids[0]) view.append(...ctx.head(`${ids[0]} is a number on these systems. Each one is another radio or device.`), several(ctx, ids[0]));
  else directory(view, ctx);
}

export default {
  title: "One radio or device",
  styles: true,
  render,
  leave(view) {
    document.querySelector("dialog[open]")?.close(); // it would act on this page from another one
    views.get(view)?.pause();
  },
  resume: (view) => views.get(view)?.resume(),
};
