// Only the worker proposes families. A hand move follows the item through reprocessing.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { apply, editEvents, publicItem, put } from "../core/editing.js";
import { count, mhz } from "../core/format.js";
import { anchor, button, check, field, tabs } from "../core/parts.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const labels = {
  freq_hz: "Frequency (Hz)", bandwidth_hz: "Width (Hz)", seconds: "Length (s)", snr_db: "Strength (dB)",
  modulation: "Modulation", symbol_rate: "Symbols/s", deviation_hz: "Deviation (Hz)", repeat_seconds: "Repeat (s)",
};
const here = (filters) => link("unknown", { filters });
const title = (id, names) => names[id] || `Group ${id.slice(0, 8)}`;
const shown = (n) => typeof n === "number" ? String(Number(n.toPrecision(8))) : n ?? "";
const work = ({ key, recording }) => link("workbench", { filters: { recording, key } });
const identity = (row) => row.recording + row.key;

function filters(ctx, view) {
  const form = h("form", { class: "card unknown-form", on: { submit: (event) => {
    event.preventDefault();
    ctx.go(here({ view, merge: ctx.filters.merge, ...Object.fromEntries(new FormData(form)) }));
  } } }, h("div", { class: "unknown-fields" }, Object.entries(labels).map(([name, label]) =>
    field(label, { name, value: ctx.filters[name]?.[0] }))),
  h("div", { class: "acts" }, h("button", { type: "submit", class: "btn main" }, "Filter"),
    anchor("Reset", here({ view, merge: ctx.filters.merge })),
    h("span", { class: "small quiet" }, "Use a number or range such as 10..30, or an exact modulation. Blank measurements never match.")));
  return form;
}

function rename(group, name) {
  edit({ title: "Name this group", body: field("Name", { name: "name", value: name, maxlength: 120, hint: "Leave blank to remove the name." }),
    onSave: ({ name: text }) => apply({ kind: "group_name", subject: group, value: text.trim() || null, was: name || null }) });
}

async function preview(ctx, group, action, omit, target, names) {
  try {
    const result = await put("/unknown/preview", { group, action, omit, target });
    if (ctx.signal.aborted || !ctx.active()) return;
    const tag = action === "tag";
    const status = h("p", { role: "status" });
    const destination = tag ? "once, without a rule" : target ? `into ${title(target, names)}` : "into a new group";
    const verb = { tag: "Tag", split: "Split", merge: "Merge" }[action];
    edit({ title: `${verb} preview`, body: [h("p", {}, `${verb} ${count(result.items)} from ${title(group, names)} ${destination}.`),
      tag && field("Tag", { name: "tag", required: true, maxlength: 120 }), status],
    onSave: async (data) => {
      const change = tag ? { kind: "tag", value: true, tag: data.tag } : { kind: "signal_group", value: result.target };
      const reply = await apply({ ...change, selection: result.selection }, status);
      if (!tag && reply.counts?.done && !ctx.signal.aborted && ctx.active()) ctx.go(here({ group: result.target }));
    } });
  } catch (error) { toast(error.message); }
}

function groups(ctx, data, merge) {
  const grouped = Map.groupBy(data.items, (row) => row.group);
  return h("ul", { class: "cards" }, [...grouped].map(([group, rows]) => {
    const one = rows[0];
    const stats = [["On page", rows.length], ["Width (Hz)", one.bandwidth_hz], ["Symbols/s", one.symbol_rate]];
    return h("li", { class: "card" }, h("h2", {}, anchor(title(group, data.names), here({ group }), { cls: "" })),
      h("b", {}, one.freq_hz && mhz(one.freq_hz), one.modulation && ` · ${one.modulation}`),
      h("dl", { class: "stats" }, stats.map(([name, value]) => h("div", {}, h("dt", {}, name), h("dd", {}, shown(value))))),
      h("p", { class: "small quiet" }, full(one.t)), data.writable && merge && merge !== group &&
      button("Merge here", () => preview(ctx, merge, "merge", [], group, data.names)));
  }));
}

function difference(value) {
  if (value === undefined) return null;
  const text = typeof value === "boolean" ? (value ? "same" : "different") : `${value > 0 ? "+" : ""}${shown(value)}`;
  return h("small", { class: value === 0 || value === true ? "quiet" : "unknown-delta" }, text);
}

function table(data, select, list) {
  const reference = data.reference;
  function row(one, base = false) {
    return h("tr", { class: base && "unknown-base" }, select && h("td", {}, !base && select(one)),
      h("th", { scope: "row" }, base && h("b", {}, "Reference burst"),
        one.key ? anchor(full(one.t), work(one), { cls: "" }) : full(one.t)),
      list && h("td", {}, anchor(title(one.group, data.names), here({ group: one.group }), { cls: "" })),
      Object.keys(labels).map((name) => h("td", {}, shown(one[name]), difference(one.difference?.[name]))));
  }
  return h("div", { class: "card unknown-table" }, h("table", {},
    h("thead", {}, h("tr", {}, [select && "Keep", "Heard", list && "Group", ...Object.values(labels)].filter(Boolean).map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, reference && row(reference, true), data.items.map((one) => row(one)))));
}

function review(ctx, data, group, out, refresh) {
  const ref = data.reference;
  const omit = new Map();
  const split = button("Split omitted", () => preview(ctx, group, "split", [...omit.values()], null, data.names), { disabled: true });
  const status = h("span", { role: "status" }, "All included");
  const select = (one) => check("", { checked: !omit.has(identity(one)), "aria-label": `Keep ${full(one.t)}`, on: { change: (event) => {
    if (event.target.checked) omit.delete(identity(one));
    else omit.set(identity(one), publicItem(one));
    status.textContent = `${count(omit.size)} omitted`;
    split.disabled = !omit.size;
  } } });
  const rule = link("rules", { tab: "new", filters: { type: "unknown", kind: "signal", freq: ref.freq_hz, modulation: ref.modulation } });
  const body = h("div");
  const back = [];
  let moving = false;
  function show(page, after) {
    async function go(next, earlier) {
      if (moving) return;
      moving = true;
      try {
        const reply = await get("/unknown", { group, after: next }, ctx.signal);
        if (earlier) back.pop(); else back.push(after);
        if (!reply.reference || identity(reply.reference) !== identity(ref)) return refresh();
        show(reply, next);
      } catch (error) { if (!ctx.signal.aborted) toast(error.message); }
      finally { moving = false; }
    }
    body.replaceChildren(h("div", { class: "acts" },
      back.length > 0 && button("Previous members", () => go(back.at(-1), true)),
      page.after && button("Next members", () => go(page.after, false)),
      h("p", { class: "quiet small" }, `${count(page.items.length)} on this page. Differences from the newest burst appear below each measurement.`)),
    table(page, page.writable && select));
  }
  out.append(h("div", {}, h("div", { class: "acts" }, h("h2", {}, title(group, data.names)),
    data.writable && button("Name this group", () => rename(group, data.names[group])),
    anchor("Membership changes", here({ view: "moves", group })), anchor("All groups", here())),
  data.writable && h("section", { class: "card unknown-actions" }, h("div", { class: "acts" },
    button("Tag once", () => preview(ctx, group, "tag", [...omit.values()], null, data.names), { cls: "main" }),
    split, status, anchor("Merge whole group", here({ merge: group })), anchor("Make a rule", rule)),
  h("p", { class: "quiet small" }, "Tag all checked members across pages once, or preview a rule for current and later signals using the reference frequency and modulation. Rules ignore hand picks.")),
  data.after && h("div", { class: "acts" }, "Sample from the latest bursts:", data.items.slice(0, 3).map((one) => anchor(full(one.t), work(one)))), body));
  show(data);
}

function render(view, ctx) {
  ctx.active = () => view.isConnected;
  const { group: [group] = [], merge: [merge] = [], view: [mode = "clear"] = [] } = ctx.filters;
  const out = h("div");
  const choices = [["clear", "Groups"], ["signals", "Clear signals"], ["faint", "Faint energy"], ["moves", "Membership changes"]];
  view.append(...ctx.head("Review signals by likeness. Faint energy is listed separately."),
    tabs("Unknown signals", choices.map(([id, name]) => [name, here({ view: id }), mode === id])),
    h("section", { class: "unknown-body" }, !group && mode !== "moves" && filters(ctx, mode), out));
  let version = 0;
  async function load() {
    const mine = ++version;
    out.replaceChildren(message("loading"));
    try {
      const data = await get("/unknown", { ...ctx.filters, view: mode === "signals" ? "clear" : mode }, ctx.signal);
      if (mine !== version) return;
      out.replaceChildren();
      if (data.loading) out.append(h("p", { role: "status" }, "Refresh in progress. Results may be incomplete.", button("Refresh", load)));
      if (group && data.reference) return review(ctx, data, group, out, load);
      if (merge) out.append(h("p", {}, "Choose the destination group. Preview before saving. ", anchor("Cancel", here({ group: merge }))));
      if (mode === "moves") out.append(h("p", {}, "Last replacement of each recording. ", group && anchor("Back to group", here({ group }))));
      if (!data.items.length) out.append(message("empty", { title: "No matches on this page", text: data.after ? "Continue to older signals." : "Try another group or filter." }));
      else if (mode === "moves") out.append(h("ul", { class: "plain card" }, data.items.map((one) => h("li", {},
        anchor(title(one.group, data.names), here({ group: one.group }), { cls: "" }), one.joined ? " · Joined · " : " · Left · ",
        full(one.t), h("small", {}, ` · ${one.recording} · ${one.key}`)))));
      else if (mode === "clear") out.append(groups(ctx, data, merge));
      else out.append(table(data, null, mode === "signals"));
      if (data.after) out.append(anchor(`Continue before ${full(data.through)}`, here({ ...ctx.filters, after: data.after })));
    } catch (error) {
      if (!ctx.signal.aborted && mine === version) out.replaceChildren(message("error", { text: error.message, actions: [button("Try again", load)] }));
    }
  }
  view.reload = load;
  editEvents.addEventListener("edited", () => { if (view.isConnected) load(); }, { signal: ctx.signal });
  load();
}

export default { title: "Unknown signals", styles: true, render, resume: (view) => view.reload() };
