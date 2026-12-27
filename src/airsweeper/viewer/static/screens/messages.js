// Messages, address-only pages and batch checks are three views of the shared Search list.
import { link } from "../core/address.js";
import { h } from "../core/dom.js";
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

function controls(ctx, group) {
  const now = ctx.address.filters;
  const names = (name) => now[name]?.[0];
  function apply(event) {
    event.preventDefault();
    const filters = { ...now };
    for (const [name, value] of new FormData(event.target)) {
      // An unchanged single-value control must not replace a repeated filter from a link.
      if (value.trim() !== (names(name) || "")) filters[name] = value.trim();
    }
    ctx.go(link("messages", { tab: ctx.tab, filters }), { replace: true });
  }
  return h("form", { class: "message-controls controls", "aria-label": "Filter messages", on: { submit: apply } },
    field("Check", { name: "check", "aria-label": "Check", value: names("check"), options: CHECK }),
    group !== "batches" && h("fieldset", {}, h("legend", {}, "Pager filters"),
      PAGER.map(([label, key]) => field(label, { name: `field.${key}`, value: names(`field.${key}`), ...FORM[key] }))),
    h("button", { class: "btn main", type: "submit" }, "Apply filters"));
}

const when = (row) => h("time", { datetime: row.t, "data-tip": full(row.t) }, h("span", {}, date(row.t)), h("span", {}, time(row.t)));
const check = (row) => row.payload_state === "incomplete" && row.checked === "passed"
  ? badge("Header check passed", { icon: "check", tone: "good" }) : CHECKS[row.checked]();
const signal = ({ recording, key }) => anchor("View signal", link("workbench", { filters: { recording, key } }), { cls: "message-signal" });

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
    group !== "batches" && { label: "Text", cell: preview, cls: "message-words" },
    { label: "Type", cell: (row) => [row.title, group === "batches" && signal(row)] },
    group === "messages" && { label: "Sender", cell: (row) => people(row, ["sender", "source"]) },
    group !== "batches" && { label: "Recipient", cell: (row) => people(row, ["receiver", "destination", "recipient", "group"]) },
    { label: "Check", cell: check },
  ].filter(Boolean);
}

function render(view, ctx) {
  const group = Object.hasOwn(MESSAGE_GROUPS, ctx.tab) ? ctx.tab : "messages";
  const list = resultList(ctx, {
    fixed: { message_group: group }, endpoint: "/messages", grid: { label: MESSAGE_GROUPS[group], columns: columns(group) },
  });
  const words = {
    messages: "Read the text, and check how it was received. A passed header check does not mean the handset text was assembled.",
    pages: "These pages have an address, but no message text was read.",
    batches: "These checks cover words in a batch. They do not establish a page or a message.",
  };
  view.append(...ctx.head(), h("section", { class: "message-list", "aria-label": MESSAGE_GROUPS[group] },
    tabs("Message lists", Object.entries(MESSAGE_GROUPS).map(([value, label]) => [label,
      link("messages", { tab: value === "messages" ? undefined : value, filters: ctx.address.filters }), value === group])),
    h("p", { class: "quiet" }, words[group]), controls(ctx, group), list.node));
  views.set(view, list);
}

export default {
  title: "Messages and data", styles: true, render,
  leave: (view) => views.get(view)?.pause(), resume: (view) => views.get(view)?.resume(),
};
