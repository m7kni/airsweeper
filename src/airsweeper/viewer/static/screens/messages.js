// The message lists share Search filters, counts and cursors.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { mhz } from "../core/format.js";
import { roleHeading } from "../core/names.js";
import { anchor, badge, CHECKS, field, protectionBadge, tabs } from "../core/parts.js";
import { MESSAGE_GROUPS, resultList } from "../core/results.js";
import { completeQuery } from "../core/search-complete.js";
import { date, full, time } from "../core/time.js";
import { recipientGroups } from "./messages/groups.js";

const views = new WeakMap();
const CHECK = [["", "Any"], ["passed", "Passed"], ["failed", "Failed"], ["none", "No check"]];
const ORDER = [["newest", "Newest"], ["oldest", "Oldest"], ["strongest", "Strongest"],
  ["frequency", "Frequency"], ["longest", "Longest"], ["shortest", "Shortest"]];
const TIME_RANGE = [["", "Use the dates below"], ["1", "Last hour"], ["24", "Last 24 hours"],
  ["168", "Last 7 days"], ["all", "All time"]];
const SENDER = ["sender", "source"];
const RECIPIENT = ["receiver", "destination", "recipient", "group"];
const ROLES = { "": [], sender: SENDER, recipient: RECIPIENT };
const PAGER = [
  ["Address", "address"], ["Function", "function"], ["Speed (baud)", "speed"],
  ["Certainty", "certainty"], ["Corrected bits", "corrected_bits"],
];
const FORM = {
  function: { type: "number", min: 0, max: 3 },
  speed: { type: "number", min: 1 },
  corrected_bits: { type: "number", min: 0 },
};
const STATE = { __proto__: null, complete: "Complete", incomplete: "Incomplete", encrypted: "Encrypted" };
const TIERS = [["", "Any"], ["clear", "Clear"], ["default_key", "Default key"], ["obfuscated", "De-whitened"],
  ["scrambled", "Scrambled"], ["access_restricted", "Access restricted"], ["encrypted", "Encrypted"]];

const PAGER_TYPES = ["pocsag", "flex"];
const isPager = (type) => PAGER_TYPES.includes(type);
const onlyPagers = (types = []) => types.length > 0 && types.every(isPager);

// These controls include both edges in whole hertz. Leave other linked frequency forms alone.
function boundsInHertz(freq) {
  const exact = /^(\d+)(?:~0)?$/.exec(freq);
  if (exact) return { low: exact[1], high: exact[1] };
  const [, low = "", edge = ""] = /^(\d*)\.\.(\d*)$/.exec(freq) || [];
  return { low, high: Number(edge) > 0 ? String(Number(edge) - 1) : "" };
}

const messageLink = (ctx, filters, tab = ctx.tab, sort = ctx.address.sort) =>
  link("messages", { tab, sort, filters });

function controls(ctx, group) {
  const now = ctx.address.filters;
  const names = (name) => name === "q" ? now.q?.join(" ") : now[name]?.[0];
  const reports = group === "reports";
  const clear = reports && ["yes", "true"].includes(names("checked_clear"));
  const bounds = boundsInHertz(names("freq"));
  const roles = now.role || [];
  const role = Object.keys(ROLES).find((name) =>
    ROLES[name].length === roles.length && ROLES[name].every((one) => roles.includes(one))) ?? "linked";
  const directions = [["", "Any role"], ["sender", "Sender"], ["recipient", "Recipient"]];
  if (role === "linked") directions.push(["linked", "Roles in this link"]);
  function apply(event) {
    event.preventDefault();
    const filters = { ...now };
    const data = new FormData(event.target);
    const low = data.get("low"), high = data.get("high");
    if (low !== bounds.low || high !== bounds.high) {
      filters.freq = low || high ? `${low ? Number(low) : ""}..${high ? Number(high) + 1 : ""}` : "";
    }
    const direction = data.get("identity_role");
    if (!data.get("id").trim()) delete filters.role;
    else if (direction !== role) filters.role = ROLES[direction];
    const preset = data.get("period");
    for (const one of ["low", "high", "identity_role", "period"]) data.delete(one);
    if (preset) {
      const end = Date.now();
      filters.from = preset === "all" ? "" : new Date(end - Number(preset) * 3600e3).toISOString();
      filters.to = preset === "all" ? "" : new Date(end).toISOString();
      data.delete("from");
      data.delete("to");
    }
    for (const [name, value] of data) {
      if (reports && name === "check") {
        if (value === "clear") {
          delete filters.check;
          filters.checked_clear = "yes";
          continue;
        }
        delete filters.checked_clear;
      }
      // An unchanged single-value control must not replace a repeated filter from a link.
      const text = value.trim();
      if (text === (names(name) || "")) continue;
      const utc = (name === "from" || name === "to") && text && !/(?:Z|[+-]\d{2}:?\d{2})$/.test(text);
      filters[name] = utc ? `${text}Z` : text;
    }
    if (filters.mode === "exact") delete filters.mode;
    ctx.go(messageLink(ctx, filters), { replace: true });
  }
  const pager = (group === "messages" || group === "pages") &&
    h("fieldset", { hidden: true, disabled: true }, h("legend", {}, "Pager filters"),
      PAGER.map(([label, key]) => field(label, { name: `field.${key}`, value: names(`field.${key}`), ...FORM[key] })));
  const reading = { type: "number", min: 0, max: 1e13 - 1, step: 1 };
  const node = h("form", { class: "message-controls controls", "aria-label": "Filter messages", on: { submit: apply } },
    field("Words", { name: "q", type: "search", value: names("q") }),
    field("Match", { name: "mode", "aria-label": "Match", value: names("mode"), options: [["exact", "Exact"], ["fuzzy", "Fuzzy"]] }),
    field("Time range", { name: "period", "aria-label": "Time range", options: TIME_RANGE }),
    field("From (UTC)", { name: "from", value: names("from"), placeholder: "YYYY-MM-DDTHH:MM" }),
    field("Before (UTC)", { name: "to", value: names("to"), placeholder: "YYYY-MM-DDTHH:MM" }),
    field("Protocol", { name: "type", value: names("type"), placeholder: "e.g. lrpt" }),
    field("Protection", { name: "protection", value: names("protection"), options: TIERS }),
    field("Low (Hz)", { name: "low", value: bounds.low, ...reading }),
    field("High (Hz, inclusive)", { name: "high", value: bounds.high, ...reading }),
    field("Sender or recipient", { name: "id", value: names("id") }),
    field("Identity role", { name: "identity_role", "aria-label": "Identity role", value: role, options: directions }),
    field("Receiver", { name: "receiver", value: names("receiver") }),
    field("Check", { name: "check", "aria-label": "Check", value: clear ? "clear" : names("check"),
      options: reports ? [...CHECK, ["clear", "Checked and clear"]] : CHECK }),
    pager, h("button", { class: "btn main", type: "submit" }, "Apply filters"));
  function scope(types) {
    if (!pager) return;
    // The service already limits address-only pages to pagers.
    const show = group === "pages" ? !types.length || types.some(isPager) : onlyPagers(types);
    pager.hidden = pager.disabled = !show;
  }
  return { node, scope };
}

const when = (row) => h("time", { datetime: row.t, "data-tip": full(row.t) }, h("span", {}, date(row.t)), h("span", {}, time(row.t)));
const check = (row) => row.payload_state === "incomplete" && row.checked === "passed"
  ? badge("Header check passed", { icon: "check", tone: "good" }) : CHECKS[row.checked]();
function signal({ recording, key, t }) {
  // The service gives microseconds. A Date would lose the last three digits.
  const precise = full(t).replace(/\d\d:\d\d:\d\d/, (clock) => clock + t.slice(19, -1));
  return h("div", { class: "message-signal" }, h("div", { class: "acts small" },
    h("time", { datetime: t }, precise),
    anchor("View signal", link("workbench", { filters: { recording, key } }), { cls: "" })));
}

const person = (who) => who.name ? `${who.name} (${who.value})` : who.value;
const people = (row, roles) => [...new Map(row.identities.filter((who) => roles.includes(who.role))
  .map((who) => [who.id, who])).values()];

function preview(row) {
  const handset = ["dmr", "dmr-data", "tetra"].includes(row.type);
  const state = STATE[row.payload_state] || (handset && row.text ? "Text read" : "");
  const words = row.text || (row.payload_state === "incomplete" ? "No text assembled" : row.text_state === "hidden" ? "Text not shown" : "No text");
  return h("div", {}, state && h("b", { class: "message-state" }, state),
    h("span", { class: row.text ? "message-preview" : "quiet" }, words), signal(row));
}

function columns(group, recipients) {
  return [
    { label: "Time", cell: when, cls: "message-time" },
    { label: "Frequency", cell: (row) => row.freq_hz == null ? "Not known" : mhz(row.freq_hz), num: true },
    group === "reports" && { label: "Report", cls: "message-words",
      cell: (row) => [h("span", {}, STATE[row.payload_state] || row.report || "No summary available"), signal(row)] },
    (group === "messages" || group === "pages") && { label: "Text", cell: preview, cls: "message-words" },
    { label: "Type", cell: (row) => [row.title, protectionBadge(row.protection || (row.encrypted ? "encrypted" : "clear"), {
      headerOnly: row.header_only, keySource: row.key_source,
    }), group === "batches" && signal(row)] },
    (group === "messages" || group === "reports") && { label: roleHeading("sender"),
      cell: (row) => people(row, SENDER).map(person).join(", ") || "Not known" },
    recipients && { label: roleHeading("receiver"), cell: (row) => recipients.cell(people(row, RECIPIENT).map((who) => ({
      id: who.id, label: person(who),
    }))) },
    { label: "Check", cell: check },
  ].filter(Boolean);
}

function picture(one) {
  const type = one.type.toUpperCase();
  const url = `/api/v1/pictures/${one.recording}/${one.key}/image`;
  const thumb = h("a", { href: url, "aria-label": `Open full-size ${type} picture, ${full(one.t)}, ${mhz(one.frequency)}` });
  const img = h("img", { alt: `${type} satellite image`, width: one.width, height: one.height, loading: "lazy",
    on: { error: () => thumb.replaceWith(h("p", { class: "quiet", role: "status" }, "Picture unavailable")) } });
  thumb.append(img);
  img.src = `${url}?preview=1`;
  return h("figure", {}, thumb, h("figcaption", {}, type, " · ", h("time", { datetime: one.t }, full(one.t)), " · ", mhz(one.frequency)));
}

function reportGallery() {
  const status = h("p", { class: "quiet", role: "status" });
  const grid = h("div", { class: "report-picture-grid" });
  const node = h("section", { hidden: true, class: "report-pictures", "aria-label": "Satellite pictures" },
    h("h2", {}, "Satellite pictures"), status, grid);
  let shown;
  async function show(reply, signal) {
    if (!reply.filter.checked_clear || shown === reply) return;
    node.hidden = false;
    status.textContent = "Loading satellite pictures…";
    grid.replaceChildren();
    try {
      const { items } = await get("/messages/pictures", { filter: JSON.stringify(reply.filter), marker: reply.marker }, signal);
      if (signal.aborted) return;
      shown = reply;
      status.textContent = items.length ? "Up to eight pictures, newest first." : "No satellite pictures match these filters.";
      grid.replaceChildren(...items.map(picture));
    } catch (error) {
      if (!signal.aborted) status.textContent = error.status === 404
        ? "This viewer does not support pictures alongside reports."
        : "Satellite pictures could not be loaded.";
    }
  }
  return { node, show };
}

function render(view, ctx) {
  const group = Object.hasOwn(MESSAGE_GROUPS, ctx.tab) ? ctx.tab : "messages";
  const form = controls(ctx, group);
  const box = form.node.elements.q;
  if (box) completeQuery(box, ctx.signal);
  const gallery = group === "reports" && reportGallery();
  const filters = ctx.address.filters;
  const recipients = group !== "batches" && recipientGroups((id) => messageLink(ctx, {
    ...filters, id, role: RECIPIENT,
  }));
  const sort = ctx.address.sort;
  const order = field("Sort by", { id: "message-sort", "aria-label": "Sort by", value: !sort || sort === "-t" ? "newest" : sort,
    options: ORDER, on: { change: ({ target }) => ctx.go(messageLink(ctx, filters, ctx.tab, target.value)) } });
  const shortcut = group === "messages" && h("span", { hidden: true }, " ",
    anchor("Pager messages only", messageLink(ctx, { ...filters, type: PAGER_TYPES }), { cls: "" }));
  const list = resultList(ctx, {
    sort,
    open(update) {
      const next = { ...update(filters) };
      // A role qualifies an identity. Removing the last identity must not strand its roles.
      if (filters.id?.length && !next.id?.length) delete next.role;
      ctx.go(messageLink(ctx, next), { replace: true });
    },
    answered(reply, signal) {
      // Include type restrictions in Words, not just those in the address.
      const { types = [] } = reply.filter;
      form.scope(types);
      if (shortcut) shortcut.hidden = types.length > 0;
      gallery && gallery.show(reply, signal);
    },
    fixed: { message_group: group }, endpoint: "/messages", grid: { label: MESSAGE_GROUPS[group], columns: columns(group, recipients) },
  });
  if (recipients) recipients.attach(list.node.querySelector("tbody"), ctx.signal);
  const words = {
    messages: "Choose Fuzzy to allow small spelling differences. A passed header check does not mean the handset text was assembled.",
    reports: "Choose Checked and clear for satellite pictures and to leave out failed checks, missing checks and reports that are not clear. Select a row for details.",
    pages: "These pages have an address, but no message text was read.",
    batches: "These checks cover words in a batch. They do not establish a page or a message.",
  };
  function address(tab) {
    const next = { ...filters };
    if (tab !== "reports") delete next.checked_clear;
    if (tab === "batches" || tab === "reports") {
      if (onlyPagers(next.type)) delete next.type;
      for (const [, key] of PAGER) delete next[`field.${key}`];
    }
    return link("messages", { tab: tab === "messages" ? undefined : tab, sort, filters: next });
  }
  view.append(...ctx.head(), h("section", { class: "message-list", "aria-label": MESSAGE_GROUPS[group] },
    tabs("Message lists", Object.entries(MESSAGE_GROUPS).map(([value, label]) => [value === "messages" ? "Text messages" : label, address(value), value === group])),
    h("p", { class: "quiet" }, words[group], shortcut), form.node,
    h("div", { class: "controls" }, order, recipients && recipients.control),
    gallery && gallery.node, list.node));
  views.set(view, list);
}

export default {
  title: "Messages and data", styles: true, render,
  leave(view) {
    // Close suggestions before the router detaches this cached view.
    view.querySelector('.message-controls input[name="q"]')?.blur();
    views.get(view)?.pause();
  },
  resume: (view) => views.get(view)?.resume(),
};
