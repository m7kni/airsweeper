// Packet checks describe each reception. The optional LoRa payload check is separate.
import { link } from "../core/address.js";
import { get, send } from "../core/api.js";
import { h } from "../core/dom.js";
import { count, mhz } from "../core/format.js";
import { burstFacts, collapseBursts } from "../core/bursts.js";
import { anchor, badge, button, check, CHECKS, field, protectionBadge } from "../core/parts.js";
import { table, tableRow } from "../core/rows.js";
import { message, region } from "../core/states.js";
import { dateOf, full, moment, moments, time, zoneLabel } from "../core/time.js";
import exportAction from "../actions/export.js";

const LABELS = { type: "Type", q: "Words", id: "Identity", snr_min: "Minimum SNR (dB)", symbol_rate: "Symbol rate", tolerance: "Within (Bd)",
  variant: "Variant", address: "Address", path: "Path", check: "Check", freq: "Frequency", receiver: "Receiver",
  encrypted: "Protection", protection: "Protection", payload_checked: "LoRa payload check", tag: "Tag",
  from: "From", to: "Until", group: "Grouping" };
const CHECK = { passed: "Passed", failed: "Failed", none: "No check" };
const TIERS = [["clear", "Clear"], ["default_key", "Default key"], ["obfuscated", "De-whitened"],
  ["scrambled", "Scrambled"], ["access_restricted", "Access restricted"], ["encrypted", "Encrypted"]];
const PROTECTION = { false: "Clear", true: "Encrypted", ...Object.fromEntries(TIERS) };
const CRC = { true: "Passed", false: "Present, not verified", absent: "Not present", unknown: "Presence not known" };
const SORTS = [["", "Newest first"], ["oldest", "Oldest first"], ["frequency", "Lowest frequency first"], ["strongest", "Strongest SNR first"]];
const GROUPS = [["", "No grouping"], ["protocol", "By protocol"], ["frequency", "By frequency"]];
const PREVIEW = { type: "Frame", factor: "Spreading factor", coding_rate: "Coding rate", frame_bits: "Bits",
  modulation: "Modulation", opcode: "Opcode", medium: "Medium", manufacturer: "Manufacturer" };
const EXPORT = ["t", "type", "title", "freq_hz", "snr_db", "receiver", "encrypted", "protection", "header_only", "key_source", "checked", "symbol_rate", "variant",
  "address", "path", "path_hidden", "payload_check", "decoded_summary", "key", "recording"];

function packetsLink(filters, sort, group, after) {
  return link("packets", { sort, filters: { ...filters, group, after } });
}

function local(value) {
  if (!value || !Number.isFinite(Date.parse(value))) return "";
  return `${dateOf(value)}T${time(value).slice(0, 8).replace(/:00$/, "")}`;
}

function parseField(spec) {
  const found = /^([A-Za-z0-9_.-]+)\s*(>=|<=|>|<|=)\s*(.+)$/.exec(spec.trim());
  if (!found) return null;
  return [`field.${found[1]}${found[2] === "=" ? "" : found[2]}`, found[3]];
}

function controls(ctx, filters, sort, group, collapseBox) {
  const problem = h("p", { id: "packet-date-error", class: "problem live-empty", role: "alert" });
  const clear = () => {
    problem.textContent = "";
    form.elements.to.removeAttribute("aria-invalid");
    form.elements.to.removeAttribute("aria-describedby");
  };
  function apply(hours) {
    const { sort, group, field: spec, ...given } = Object.fromEntries(new FormData(form));
    if (spec && spec.trim()) {
      const made = parseField(spec);
      if (made) given[made[0]] = made[1];
    }
    if (hours) {
      if (!form.reportValidity()) return;
      const now = Date.now();
      given.to = "";
      // Use the instant rather than a local datetime, which can repeat on a clock-change day.
      given.from = new Date(now - hours * 3600000).toISOString();
    }
    for (const key of ["from", "to"]) {
      const text = given[key];
      if (!text || hours) continue;
      if (text === local(filters[key])) given[key] = filters[key]; // retain the linked instant and its precision
      else given[key] = new Date(moments(text).at(key === "from" ? 0 : -1) ?? moment(text)).toISOString();
    }
    if (Date.parse(given.from) >= Date.parse(given.to)) {
      problem.textContent = "From must be before Until.";
      form.elements.to.setAttribute("aria-invalid", "true");
      form.elements.to.setAttribute("aria-describedby", problem.id);
      form.elements.to.focus();
      return;
    }
    if (!given.symbol_rate) delete given.tolerance;
    ctx.go(packetsLink(given, sort, group));
  }
  const submit = (event) => {
    event.preventDefault();
    apply();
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
  const dynamic = Object.entries(filters).filter(([name]) => name.startsWith("field."));
  const form = h("form", { class: "controls card packet-filters", role: "search", "aria-label": "Filter packets", on: { submit, input: clear } },
    type,
    field("Words", { name: "q", type: "search", value: filters.q }),
    field("Identity", { name: "id", value: filters.id }),
    field("Minimum SNR (dB)", { name: "snr_min", type: "number", step: "any", value: filters.snr_min }),
    ...dynamic.map(([name, value]) => field(`Field ${name.slice(6)}`, { name, value })),
    field("Decoder field", { name: "field", value: "", hint: "name=value or name>=20", placeholder: "e.g. opcode=4" }),
    field("Symbol rate (Bd)", { name: "symbol_rate", type: "number", step: "any", value: filters.symbol_rate }),
    field("Within (Bd)", { name: "tolerance", type: "number", min: "0", step: "any", hint: "0 for exact",
      value: filters.tolerance ?? (filters.symbol_rate ? "0" : "0.5") }),
    field("Variant", { name: "variant", value: filters.variant }),
    field("Address", { name: "address", value: filters.address }),
    field("Path", { name: "path", value: filters.path, hint: "One exact hop" }),
    field("Check", { name: "check", options: [["", "Any"], ...Object.entries(CHECK)], value: filters.check }),
    field("Frequency (Hz)", { name: "freq", type: "number", min: "0", step: "1", value: filters.freq }),
    field("Receiver", { name: "receiver", value: filters.receiver, hint: "Exact receiver name" }),
    field("Protection", { name: "protection", options: [["", "Any"], ...TIERS], value: filters.protection }),
    field("LoRa payload check", { name: "payload_checked", options: [["", "Any"], ...Object.entries(CRC)], value: filters.payload_checked }),
    field("Tag", { name: "tag", value: filters.tag }),
    field("Sort", { name: "sort", options: SORTS, value: sort }),
    field("Group this page", { name: "group", options: GROUPS, value: group }),
    collapseBox,
    ...["from", "to"].map((name) => field(`${LABELS[name]} (${zoneLabel()})`, {
      name, type: "datetime-local", step: "1", value: local(filters[name]),
    })),
    h("div", { class: "acts", role: "group", "aria-label": "Time presets" },
      button("Last 24 hours", () => apply(24), { cls: "small" }),
      button("Last 7 days", () => apply(168), { cls: "small" })),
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

function preview(row) {
  if (row.summary?.length) return row.summary.map((part) => `${part.label}: ${part.value}`).join(" · ");
  const summary = row.decoded_summary;
  return Object.entries(PREVIEW).flatMap(([k, label]) => summary?.[k] != null ? [`${label}: ${summary[k]}`] : []).join(" · ");
}

function packetColumns(narrow, items) {
  return [
    { label: `Time (${zoneLabel()})`, cell: (r) => full(r.t) },
    { label: "Type", cell: (r) => {
      const tier = protectionBadge(r.protection || (r.encrypted ? "encrypted" : "clear"), {
        headerOnly: r.header_only, keySource: r.key_source,
      });
      return [r.title, tier && h("span", { class: "packet-encrypted" }, tier)];
    } },
    { label: "Frequency", num: true, cell: (r) => Number.isFinite(r.freq_hz) ? narrow("freq", r.freq_hz, mhz(r.freq_hz)) : "Not known" },
    { label: "SNR", num: true, cell: (r) => Number.isFinite(r.snr_db) ? `${Number(r.snr_db.toFixed(1))} dB` : "Not known" },
    { label: "Receiver", cell: (r) => r.receiver ? narrow("receiver", r.receiver) : "Not known" },
    { label: "Decoded fields", cell: (r) => r.encrypted ? "Not shown" : preview(r) || "Not known" },
    { label: "Symbol rate", num: true, cell: (r) => rate(r.symbol_rate), when: (r) => r.symbol_rate !== null },
    { label: "Variant", cell: (r) => r.variant || "Not known", when: (r) => r.variant },
    { label: "Address", cell: (r) => r.address ? narrow("address", r.address) : "Not known", when: (r) => r.address },
    { label: "Path", cell: (r) => r.path_hidden ? "Not shown" : r.path.length ? r.path.flatMap((hop, i) => [i > 0 && " → ", narrow("path", hop)]) : "Not known",
      when: (r) => r.path_hidden || r.path.length },
    { label: "Check", cell: (r) => CHECKS[r.checked]() },
    { label: "Payload check (LoRa)", cell: (r) => payload(r.payload_check), when: (r) => r.payload_check },
  ].filter(({ when }) => !when || items.some(when));
}

function burstSummary(group) {
  const facts = burstFacts(group);
  return h("span", { class: "burst-summary" },
    badge(`×${facts.count}`),
    facts.span && h("span", { class: "burst-span" }, facts.span),
    facts.bestSnr && h("span", { class: "burst-best" }, `Best SNR ${facts.bestSnr}`),
    h("span", { class: "quiet small" }, `${facts.count} repeats`));
}

function rows(items, narrow, label, collapse = false) {
  const columns = packetColumns(narrow, items);
  const item = (r) => ({ key: r.key, rec: r.recording });
  if (!collapse) return table({ label, rows: items, item, columns });
  const groups = collapseBursts(items);
  const body = h("tbody", {}, groups.map((group) => {
    if (group.items.length === 1) return tableRow(group.items[0], columns, item(group.items[0]));
    const children = h("table", { class: "wide burst-children", "aria-label": `${label}: repeated` },
      h("tbody", {}, group.items.map((r) => tableRow(r, columns, item(r)))));
    return h("tr", { class: "burst-group" }, h("td", { colspan: columns.length },
      h("details", { class: "burst" }, h("summary", {}, burstSummary(group)), children)));
  }));
  return h("div", { class: "scroll card flush" },
    h("table", { class: "wide", "aria-label": label },
      h("thead", {}, h("tr", {}, columns.map((column) => h("th", { scope: "col" }, column.label)))), body));
}

function grouped(items, narrow, group, collapse = false) {
  if (!group) return rows(items, narrow, "Packets", collapse);
  const sections = new Map();
  for (const item of items) {
    const key = group === "protocol" ? item.type : item.freq_hz;
    const title = group === "protocol" ? item.title : Number.isFinite(key) ? mhz(key) : "Unknown frequency";
    if (!sections.has(key)) sections.set(key, { title, items: [] });
    sections.get(key).items.push(item);
  }
  return [...sections.values()].map(({ title, items }) =>
    h("section", {}, h("h2", {}, title), rows(items, narrow, `Packets: ${title}`, collapse)));
}

function csvCell(value) {
  if (value == null) return "";
  if (typeof value === "number") return String(value);
  const text = typeof value === "object" ? JSON.stringify(value) : String(value);
  // Do not let a decoder field or receiver label become a spreadsheet formula.
  const safe = /^[\t\r\n]/.test(text) || /^[=+\-@'|%＝＋－＠]/u.test(text.trimStart()) ? `'${text}` : text;
  return `"${safe.replaceAll('"', '""')}"`;
}

function download(items, format) {
  // Only the bounded, already-disclosed packet projection on this page goes into the file.
  const json = format === "json";
  const content = json ? JSON.stringify(items.map((row) => Object.fromEntries(EXPORT.map((name) => [name, row[name]]))), null, 2)
    : [EXPORT.join(","), ...items.map((row) => EXPORT.map((name) => csvCell(row[name])).join(",")), ""].join("\r\n");
  const href = URL.createObjectURL(new Blob([content], { type: json ? "application/json" : "text/csv;charset=utf-8" }));
  const file = h("a", { href, download: `packets.${format}` });
  file.click();
  setTimeout(() => URL.revokeObjectURL(href), 1000);
}

function total(filters, signal, state) {
  const p = h("p", { class: "quiet", role: "status" });
  async function load() {
    p.textContent = "Counting packets…";
    state.n = null;
    state.complete = false;
    try {
      const { count: n, complete } = await get("/packets/count", filters, signal);
      state.n = n;
      state.complete = complete;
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
    const keys = [...Object.keys(LABELS), ...Object.keys(ctx.filters).filter((k) => k.startsWith("field."))];
    const filters = Object.fromEntries([...new Set(keys)].filter((k) => k !== "group" && ctx.filters[k]?.length).map((k) => [k, ctx.filters[k][0]]));
    const sort = SORTS.some(([value]) => value === ctx.address.sort) ? ctx.address.sort : "";
    const group = GROUPS.some(([value]) => value === ctx.filters.group?.[0]) ? ctx.filters.group[0] : "";
    const chips = group ? { ...filters, group } : filters;
    const address = { ...ctx.address, filters: Object.fromEntries(Object.entries(chips).map(([k, v]) => [k, [v]])) };
    const countLine = h("div");
    const countState = { n: null, complete: false };
    const exportTarget = () => ({
      items: null,
      count: countState.complete ? countState.n : null,
      address: { filters: Object.fromEntries(Object.entries(filters).map(([key, value]) => [key, [value]])) },
      freezeMatches: () => send("POST", "/exports/packets", { ...filters, sort }),
    });
    let collapse = false;
    let part;
    const collapseBox = check("Collapse repeated bursts", {
      id: "packet-collapse", checked: collapse,
      on: { change: ({ target }) => { collapse = target.checked; part?.redraw(); } },
    });
    const { form, chooseTypes } = controls(ctx, filters, sort, group, collapseBox);
    const narrow = (name, value, text = value) => anchor(text, packetsLink({ ...filters, [name]: value }, sort, group), { cls: "" });
    part = region({ ...ctx, address }, {
      label: (key, value) => `${LABELS[key]}: ${{ check: CHECK, encrypted: PROTECTION, protection: PROTECTION, payload_checked: CRC, group: Object.fromEntries(GROUPS) }[key]?.[value] ?? value}`,
      load: (signal) => get("/packets", { ...filters, sort, after: ctx.filters.after?.[0] }, signal),
      show: ({ items, next, types }) => {
        chooseTypes(types);
        return [items.length ? [h("div", { class: "acts", role: "group", "aria-label": "Download this page" },
          button("Export all matching packets", () => exportAction.run(exportTarget()), { cls: "small", icon: "down" }),
          button("Download page as CSV", () => download(items, "csv"), { cls: "small" }),
          button("Download page as JSON", () => download(items, "json"), { cls: "small" })), grouped(items, narrow, group, collapse)]
          : message("empty", { title: next ? "No matches in this part of the list" : "No packets matched",
            text: next ? "Continue to the next page to look further." : "Try a different check, type or other filter." }),
        next && h("p", { class: "center" }, anchor(sort ? "More packets" : "Earlier packets", packetsLink(filters, sort, group, next)))];
      },
    });
    countLine.append(total(filters, ctx.signal, countState));
    view.append(...ctx.head("Data packets and their checks"), form, countLine, part.node);
    part.reload();
  },
};
