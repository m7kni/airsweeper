// Everything that one radio or device did, on one page: #/identity?id=dmr-radio::EX-101
//
// The address also holds the dates and the other filters of the list. The numbers at the top follow the
// dates only, and count up to the same marker as the list. A bare number, id=EX-101, leads to
// a choice between the systems that use it, and no id at all to the identities that have a name.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { heat } from "../core/chart.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { apply, askName, editEvents } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count } from "../core/format.js";
import { roleName, schemeName } from "../core/names.js";
import { anchor, button, exactIdentity, facts, field, note } from "../core/parts.js";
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
    const pick = button(label, () => open((now) => ({ ...now, kind: [one.kind] })), { cls: "link", aria: `List only: ${label}` });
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

function station({ identity, entity, members, writable }, filters) {
  const change = () => edit({
    title: "Group identities",
    body: field("Entity name", { name: "entity", value: entity || "", maxlength: 120,
      hint: "Use the same name on each radio or device at this station. Leave blank to unlink this one." }),
    onSave: ({ entity: value }) => apply({ kind: "entity", subject: identity.id, value, was: entity }),
  });
  return h("div", { class: "acts" }, entity && h("strong", {}, `Entity: ${entity}`),
    members.filter((one) => one.id !== identity.id).map((one) =>
      anchor(`${schemeName(one.scheme)}: ${one.value}`, page(one, filters), { cls: "" })),
    writable && button(entity ? "Change entity" : "Group identities", change, { cls: "small" }));
}

function company(found, filters, showAll) {
  if (!found.met_count) return h("p", { class: "quiet" }, "No item names it together with another.");
  const rows = found.met.map((one) => cells(
    anchor(called(one), page(one, filters), { cls: "" }), schemeName(one.scheme),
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
      beside({ identities: [identity] }, ctx),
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
  const numbers = overview(ctx, open);
  const list = resultList(ctx, { fixed: { id }, open, answered: numbers.follow });
  const dates = h("div", { class: "dates" }, times(filters, open),
    (filters.from || filters.to) && button("All times", () => open((now) => ({ ...now, from: [], to: [] })), { cls: "small" }));
  view.append(...ctx.head(),
    h("div", { class: "card" }, h("h2", { id: "who" }, who.value),
      facts([["System", schemeName(who.scheme)], ["Network", who.network || "Not known. Different networks can share this number."]]),
      h("div", { class: "acts" }, anchor("View on Map", link("map", { filters: { id, from: filters.from, to: filters.to } }), { cls: "btn small", icon: "map" }),
        h("details", {}, h("summary", {}, "Technical detail"), exactIdentity(id, who.scheme)))),
    dates, numbers.box, h("h2", {}, "Matching items"), list.node);
  if (who.scheme.endsWith("-group")) view.querySelector("h1").textContent = schemeName(who.scheme);
  views.set(view, list);
  editEvents.addEventListener("edited", numbers.ask, { signal: ctx.signal });
  numbers.ask();
}

/** The identities that have a name, or those with one number. */
function several(view, ctx, value) {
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
  view.append(...ctx.head(value ? `${value} is a number on these systems. Each one is another radio or device.` : "Those that have a name. Find any other with the search."), part.node);
  part.reload();
}

function render(view, ctx) {
  views.delete(view);
  const ids = ctx.address.filters.id || [];
  const who = ids.length === 1 && identityParts(ids[0]);
  if (who) one(view, ctx, ids[0], who);
  else if (ids.length > 1 || ids[0]?.includes(":")) view.append(...ctx.head(), message("empty", { title: "This address names no single identity", text: "Choose one in the search." }));
  else several(view, ctx, ids[0]);
}

export default {
  title: "One radio or device",
  styles: true,
  render,
  leave(view) {
    if (!views.has(view)) return;
    document.querySelector("dialog[open]")?.close(); // it would act on this page from another one
    views.get(view).pause();
  },
  resume: (view) => views.get(view)?.resume(),
};
