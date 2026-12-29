// Packet checks describe each reception. The optional LoRa payload check is separate.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { count } from "../core/format.js";
import { anchor, badge, button, CHECKS, field } from "../core/parts.js";
import { table } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { dateOf, full, moment, moments, time, zoneLabel } from "../core/time.js";

const LABELS = { type: "Type", symbol_rate: "Symbol rate", tolerance: "Within (Bd)", variant: "Variant", address: "Address", path: "Path", check: "Check", from: "From", to: "Until" };
const CHECK = { passed: "Passed", failed: "Failed", none: "No check" };

function local(value) {
  if (!value || !Number.isFinite(Date.parse(value))) return "";
  return `${dateOf(value)}T${time(value).slice(0, 8).replace(/:00$/, "")}`;
}

function controls(ctx, filters) {
  const problem = h("p", { id: "packet-date-error", class: "problem", role: "alert", hidden: true });
  const clear = () => {
    problem.hidden = true;
    form.elements.to.removeAttribute("aria-invalid");
    form.elements.to.removeAttribute("aria-describedby");
  };
  const submit = (event) => {
    event.preventDefault();
    const given = Object.fromEntries(new FormData(form));
    for (const key of ["from", "to"]) {
      const text = given[key];
      if (!text) continue;
      if (text === local(filters[key])) given[key] = filters[key]; // retain the linked instant and its precision
      else given[key] = new Date(moments(text).at(key === "from" ? 0 : -1) ?? moment(text)).toISOString();
    }
    if (Date.parse(given.from) >= Date.parse(given.to)) {
      problem.textContent = "From must be before Until.";
      problem.hidden = false;
      form.elements.to.setAttribute("aria-invalid", "true");
      form.elements.to.setAttribute("aria-describedby", problem.id);
      form.elements.to.focus();
      return;
    }
    if (!given.symbol_rate) delete given.tolerance;
    ctx.go(link("packets", { filters: given }));
  };
  const type = field("Type", { name: "type", value: filters.type,
    options: [["", "Any"], ...(filters.type ? [[filters.type, filters.type]] : [])] });
  const select = type.querySelector("select");
  const chooseTypes = (types) => {
    const chosen = select.value;
    const choices = types.map(({ type, title }) => [type, title]);
    if (chosen && !types.some(({ type }) => type === chosen)) choices.push([chosen, chosen]);
    select.replaceChildren(...[["", "Any"], ...choices].map(([value, title]) => h("option", { value }, title)));
    select.value = chosen;
  };
  const form = h("form", { class: "controls card packet-filters", role: "search", "aria-label": "Filter packets", on: { submit, input: clear } },
    type,
    field("Symbol rate (Bd)", { name: "symbol_rate", type: "number", step: "any", value: filters.symbol_rate }),
    field("Within (Bd)", { name: "tolerance", type: "number", min: "0", step: "any", hint: "0 for exact",
      value: filters.tolerance ?? (filters.symbol_rate ? "0" : "0.5") }),
    field("Variant", { name: "variant", value: filters.variant }),
    field("Address", { name: "address", value: filters.address }),
    field("Path", { name: "path", value: filters.path, hint: "One exact hop" }),
    field("Check", { name: "check", options: [["", "Any"], ...Object.entries(CHECK)], value: filters.check }),
    ...["from", "to"].map((name) => field(`${LABELS[name]} (${zoneLabel()})`, {
      name, type: "datetime-local", step: "1", value: local(filters[name]),
    })),
    h("button", { type: "submit", class: "btn main" }, "Filter packets"), problem);
  return { form, chooseTypes };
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
    const { form, chooseTypes } = controls(ctx, filters);
    const part = region({ ...ctx, address }, {
      label: (key, value) => `${LABELS[key]}: ${key === "check" ? CHECK[value] : value}`,
      load: (signal) => get("/packets", { ...filters, after: ctx.filters.after?.[0] }, signal),
      show: ({ items, next, types }) => {
        chooseTypes(types);
        return [items.length ? rows(items, filters) : message("empty", { title: next ? "No matches in this part of the list" : "No packets matched",
          text: next ? "Continue to earlier packets to look further back." : "Try a different check, type or other filter." }),
        next && h("p", { class: "center" }, anchor("Earlier packets", link("packets", { filters: { ...filters, after: next } })))];
      },
    });
    countLine.append(total(filters, ctx.signal));
    view.append(...ctx.head("Data packets and their checks"), form, countLine, part.node);
    part.reload();
  },
};
