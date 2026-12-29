// The message lists share Search filters, counts and cursors.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
import { mhz } from "../core/format.js";
import { roleHeading } from "../core/names.js";
import { anchor, badge, CHECKS, field, tabs } from "../core/parts.js";
import { MESSAGE_GROUPS, resultList } from "../core/results.js";
import { date, full, time } from "../core/time.js";

const views = new WeakMap();
const CHECK = [["", "Any"], ["passed", "Passed"], ["failed", "Failed"], ["none", "No check"]];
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

const PAGER_TYPES = ["pocsag", "flex"];
const isPager = (type) => PAGER_TYPES.includes(type);
const onlyPagers = (types = []) => types.length > 0 && types.every(isPager);

function controls(ctx, group) {
  const now = ctx.address.filters;
  const names = (name) => name === "q" ? now.q?.join(" ") : now[name]?.[0];
  const reports = group === "reports";
  const clear = reports && ["yes", "true"].includes(names("checked_clear"));
  function apply(event) {
    event.preventDefault();
    const filters = { ...now };
    for (const [name, value] of new FormData(event.target)) {
      if (reports && name === "check") {
        if (value === "clear") {
          delete filters.check;
          filters.checked_clear = "yes";
          continue;
        }
        delete filters.checked_clear;
      }
      // An unchanged single-value control must not replace a repeated filter from a link.
      if (value.trim() !== (names(name) || "")) filters[name] = value.trim();
    }
    if (filters.mode === "exact") delete filters.mode;
    ctx.go(link("messages", { tab: ctx.tab, filters }), { replace: true });
  }
  const pager = (group === "messages" || group === "pages") &&
    h("fieldset", { hidden: true, disabled: true }, h("legend", {}, "Pager filters"),
      PAGER.map(([label, key]) => field(label, { name: `field.${key}`, value: names(`field.${key}`), ...FORM[key] })));
  const node = h("form", { class: "message-controls controls", "aria-label": "Filter messages", on: { submit: apply } },
    group === "messages" && field("Words", { name: "q", type: "search", value: names("q") }),
    group === "messages" && field("Match", { name: "mode", "aria-label": "Match", value: names("mode"), options: [["exact", "Exact"], ["fuzzy", "Fuzzy"]] }),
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
function signal({ recording, key, t, freq_hz }) {
  // The service gives microseconds. A Date would lose the last three digits.
  const precise = full(t).replace(/\d\d:\d\d:\d\d/, (clock) => clock + t.slice(19, -1));
  return h("div", { class: "message-signal" }, h("div", { class: "acts small" },
    h("time", { datetime: t }, precise), h("span", {}, mhz(freq_hz)),
    anchor("View signal", link("workbench", { filters: { recording, key } }), { cls: "" })));
}

const people = (row, roles) => row.identities.filter((who) => roles.includes(who.role)).map((who) => who.name ? `${who.name} (${who.value})` : who.value).join(", ") || "Not known";

function preview(row) {
  const handset = ["dmr", "dmr-data", "tetra"].includes(row.type);
  const state = STATE[row.payload_state] || (handset && row.text ? "Text read" : "");
  const words = row.text || (row.payload_state === "incomplete" ? "No text assembled" : row.text_state === "hidden" ? "Text not shown" : "No text");
  return h("div", {}, state && h("b", { class: "message-state" }, state),
    h("span", { class: row.text ? "message-preview" : "quiet" }, words), signal(row));
}

function columns(group) {
  return [
    { label: "Time", cell: when, cls: "message-time" },
    group === "reports" && { label: "Report", cls: "message-words",
      cell: (row) => [h("span", {}, STATE[row.payload_state] || row.report || "No summary available"), signal(row)] },
    (group === "messages" || group === "pages") && { label: "Text", cell: preview, cls: "message-words" },
    { label: "Type", cell: (row) => [row.title, group === "batches" && signal(row)] },
    group === "messages" && { label: roleHeading("sender"), cell: (row) => people(row, ["sender", "source"]) },
    (group === "messages" || group === "pages") && { label: roleHeading("receiver"), cell: (row) => people(row, ["receiver", "destination", "recipient", "group"]) },
    { label: "Check", cell: check },
  ].filter(Boolean);
}

function render(view, ctx) {
  const group = Object.hasOwn(MESSAGE_GROUPS, ctx.tab) ? ctx.tab : "messages";
  const form = controls(ctx, group);
  const shortcut = group === "messages" && h("span", { hidden: true }, " ",
    anchor("Pager messages only", link("messages", { filters: { ...ctx.address.filters, type: PAGER_TYPES } }), { cls: "" }));
  const list = resultList(ctx, {
    answered({ filter: { types = [] } }) {
      // Include type restrictions in Words, not just those in the address.
      form.scope(types);
      if (shortcut) shortcut.hidden = types.length > 0;
    },
    fixed: { message_group: group }, endpoint: "/messages", grid: { label: MESSAGE_GROUPS[group], columns: columns(group) },
  });
  const words = {
    messages: "Choose Fuzzy to allow small spelling differences. A passed header check does not mean the handset text was assembled.",
    reports: "Choose Checked and clear to leave out failed checks, missing checks and reports that are not clear. Select a row for details.",
    pages: "These pages have an address, but no message text was read.",
    batches: "These checks cover words in a batch. They do not establish a page or a message.",
  };
  function address(tab) {
    const filters = { ...ctx.address.filters };
    if (tab !== "reports") delete filters.checked_clear;
    if (tab !== "messages") {
      delete filters.q;
      delete filters.mode;
    }
    if (tab === "batches" || tab === "reports") {
      if (onlyPagers(filters.type)) delete filters.type;
      for (const [, key] of PAGER) delete filters[`field.${key}`];
    }
    return link("messages", { tab: tab === "messages" ? undefined : tab, filters });
  }
  view.append(...ctx.head(), h("section", { class: "message-list", "aria-label": MESSAGE_GROUPS[group] },
    tabs("Message lists", Object.entries(MESSAGE_GROUPS).map(([value, label]) => [label, address(value), value === group])),
    h("p", { class: "quiet" }, words[group], shortcut), form.node, list.node));
  views.set(view, list);
}

export default {
  title: "Messages and data", styles: true, render,
  leave: (view) => views.get(view)?.pause(), resume: (view) => views.get(view)?.resume(),
};
