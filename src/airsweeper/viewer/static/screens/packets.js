// Packet checks describe each reception. The optional LoRa payload check is separate.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
import { anchor, badge, button, CHECKS, field } from "../core/parts.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { full, zoneLabel } from "../core/time.js";

const LABELS = { type: "Type", symbol_rate: "Symbol rate", tolerance: "Within (Bd)", variant: "Variant", address: "Address", path: "Path", check: "Check", from: "From", to: "Until" };
const CHECK = { passed: "Passed", failed: "Failed", none: "No check" };

function controls(ctx, types, filters) {
  const submit = (event) => {
    event.preventDefault();
    const given = Object.fromEntries(new FormData(event.currentTarget));
    if (!given.symbol_rate) delete given.tolerance;
    ctx.go(link("packets", { filters: { from: filters.from, to: filters.to, ...given } }));
  };
  const choices = types.map(({ type, title }) => [type, title]);
  if (filters.type && !types.some(({ type }) => type === filters.type)) choices.push([filters.type, filters.type]);
  return h("form", { class: "controls card packet-filters", role: "search", "aria-label": "Filter packets", on: { submit } },
    field("Type", { name: "type", options: [["", "Any"], ...choices], value: filters.type }),
    field("Symbol rate (Bd)", { name: "symbol_rate", type: "number", step: "any", value: filters.symbol_rate }),
    field("Within (Bd)", { name: "tolerance", type: "number", min: "0", step: "any", hint: "0 for exact",
      value: filters.tolerance ?? (filters.symbol_rate ? "0" : "0.5") }),
    field("Variant", { name: "variant", value: filters.variant }),
    field("Address", { name: "address", value: filters.address }),
    field("Path", { name: "path", value: filters.path, hint: "One exact hop" }),
    field("Check", { name: "check", options: [["", "Any"], ...Object.entries(CHECK)], value: filters.check }),
    h("button", { type: "submit", class: "btn main" }, "Filter packets"));
}

function payload(check) {
  if (!check) return "Not applicable";
  if (check.present === false) return badge("No payload check");
  if (check.present !== true) return badge("Presence not known", { icon: "q" });
  return check.passed ? badge("Present · Passed", { icon: "check", tone: "good" })
    : badge("Present · Not verified", { icon: "q" });
}

function rate(value) {
  if (value === null) return "Not known";
  if (Number.isInteger(value) || value < 1) return `${value} Bd`;
  return h("details", {}, h("summary", {}, `${Math.round(value)} Bd`), `${value} Bd`);
}

function rows(items, filters) {
  const narrow = (name, value) => anchor(value, link("packets", { filters: { ...filters, [name]: value } }), { cls: "" });
  return table({ label: "Packets", rows: items, item: (r) => ({ key: r.key, rec: r.recording }), columns: [
    { label: `Time (${zoneLabel()})`, cell: (r) => full(r.t) },
    { label: "Type", cell: (r) => [r.title, r.encrypted && h("span", { class: "packet-encrypted" }, badge("Encrypted", { icon: "lock" }))] },
    { label: "Symbol rate", num: true, cell: (r) => rate(r.symbol_rate) },
    { label: "Variant", cell: (r) => r.variant || "Not known" },
    { label: "Address", cell: (r) => r.address ? narrow("address", r.address) : "Not known" },
    { label: "Path", cell: (r) => r.path_hidden ? "Not shown" : r.path.length ? r.path.flatMap((hop, i) => [i > 0 && " → ", narrow("path", hop)]) : "Not known" },
    { label: "Check", cell: (r) => CHECKS[r.checked]() },
    { label: "Payload check (LoRa)", cell: (r) => payload(r.payload_check) },
  ] });
}

function total(filters, signal) {
  const p = h("p", { class: "quiet", role: "status" });
  async function load() {
    p.textContent = "Counting packets…";
    try {
      const { count: n, complete } = await get("/packets/count", filters, signal);
      const amount = `${count(n)} ${n === 1 ? "packet" : "packets"}`;
      p.textContent = complete ? amount : n ? `At least ${amount}` : "Packet count incomplete";
    } catch {
      if (!signal.aborted) p.replaceChildren("The packet count could not be read. ",
        button("Retry count", load, { cls: "small" }));
    }
  }
  load();
  return p;
}

export default {
  title: "Messages and data",
  styles: true,
  render(view, ctx) {
    const filters = Object.fromEntries(Object.keys(LABELS).filter((k) => ctx.filters[k]?.length).map((k) => [k, ctx.filters[k][0]]));
    const address = { ...ctx.address, filters: Object.fromEntries(Object.entries(filters).map(([k, v]) => [k, [v]])) };
    const countLine = h("div");
    const form = h("div");
    const part = region({ ...ctx, address }, {
      label: (key, value) => `${LABELS[key]}: ${key === "check" ? CHECK[value] : value}`,
      load: (signal) => get("/packets", { ...filters, after: ctx.filters.after?.[0] }, signal),
      show: ({ items, next, types }) => {
        form.replaceChildren(controls(ctx, types, filters));
        return [items.length ? rows(items, filters) : message("empty", { title: next ? "No matches in this part of the list" : "No packets matched",
          text: next ? "Continue to earlier packets to look further back." : "Try a different check, type or other filter." }),
        next && h("p", { class: "center" }, anchor("Earlier packets", link("packets", { filters: { ...filters, after: next } })))];
      },
    });
    form.append(controls(ctx, [], filters));
    countLine.append(total(filters, ctx.signal));
    view.append(...ctx.head("Data packets and their checks"), form, countLine, part.node);
    part.reload();
  },
};
