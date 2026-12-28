// Only the worker proposes families. A hand move follows the item through reprocessing.
import { link, parse } from "../core/address.js";
import { get } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { apply, editEvents, publicItem, put } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count, hz, mhz } from "../core/format.js";
import { anchor, button, check, facts, field, tabs } from "../core/parts.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";
import { toast } from "../core/toast.js";

const labels = {
  freq_hz: "Frequency (Hz)", bandwidth_hz: "Width (Hz)", seconds: "Length (s)", snr_db: "Strength (dB)",
  modulation: "Modulation", symbol_rate: "Symbols/s", deviation_hz: "Deviation (Hz)", repeat_seconds: "Repeat (s)",
};
const links = (ctx) => (filters) => link("unknown", { filters: { explained: ctx.filters.explained, noise: ctx.filters.noise, ...filters } });
const including = (ctx) => ctx.filters.explained?.[0] === "1";
const title = (id, names) => names[id] || `Group ${id.slice(0, 8)}`;
const shown = (n) => typeof n === "number" ? String(Number(n.toPrecision(8))) : n ?? "";
const work = ({ key, recording }) => link("workbench", { filters: { recording, key } });
const identity = (row) => row.recording + row.key;

const reasons = {
  overlap: (title) => `At the same time and place as a checked ${title} signal`,
  measured: (title) => `At the same time and place as a measured ${title} signal`,
  packet: (title, away) => `Starts and stops with a checked packet (${title}), ${away}`,
  sideband: (title, away) => `Sideband of a measured pulse train (${title}), ${away}`,
  steady: (title, away, clock) => `${title}. It fits a ${clock} clock`,
  receiver: (title) => `${title}. It fits the receiver's own clock`,
  together: (title) => `${title}. At least three other lines stop and start at the same moments`,
};

function overlap({ recording, overlap: match }) {
  if (!match) return null;
  const offset = match.offset_hz;
  const away = offset ? `${hz(Math.abs(offset))} ${offset > 0 ? "below" : "above"} this one` : "on the same frequency";
  const text = reasons[match.reason](match.title, away, match.clock);
  return h("small", {}, match.key ? anchor(text, work({ recording: match.recording ?? recording, key: match.key }), { cls: "" }) : text);
}

function likelyNoise({ seconds, snr_db: window, noise }) {
  const above = noise.above_window_db;
  const place = Math.abs(above) < 0.05 ? "exactly as strong as" : `${Math.abs(above).toFixed(1)} dB ${above < 0 ? "below" : "above"}`;
  return h("details", { class: "unknown-noise" }, h("summary", {}, "Likely noise"),
    h("p", {}, `It lasts ${Math.round(seconds * 1000)} ms and is ${place} the average of the time around it. ` +
      `That average is only ${window.toFixed(1)} dB over the noise. Noise alone often looks like this, but a weak real signal can too.`));
}

function noiseLine(ctx, hidden) {
  const showing = ctx.filters.noise?.[0] === "1";
  return h("div", { class: "unknown-hidden" }, h("div", { class: "acts" },
    h("b", {}, showing ? "Likely noise is shown and marked" : `${count(hidden)} ${hidden === 1 ? "row" : "rows"} hidden on this page as likely noise`),
    anchor(showing ? "Hide likely noise" : "Show likely noise", links(ctx)({ ...ctx.filters, after: null, noise: showing ? null : "1" }))),
  h("p", { class: "small quiet" }, "They are short, weak and barely stronger than the time around them. Some may be weak real signals. Hourly totals in the API still count them."));
}

function filters(ctx, view) {
  const here = links(ctx);
  const { merge, membership } = ctx.filters;
  const form = h("form", { class: "unknown-form", on: { submit: (event) => {
    event.preventDefault();
    ctx.go(here({ view, merge, membership, ...Object.fromEntries(new FormData(form)) }));
  } } }, h("div", { class: "unknown-fields" }, Object.entries(labels).map(([name, label]) =>
    field(label, { name, value: ctx.filters[name]?.[0] }))),
  h("div", { class: "acts" }, h("button", { type: "submit", class: "btn main" }, "Filter"),
    anchor("Reset", here({ view, merge, membership })),
    h("span", { class: "small quiet" }, "Use a number or range such as 10..30, or an exact modulation. Blank measurements never match.")));
  const active = Object.keys(labels).filter((name) => ctx.filters[name]).length;
  return h("details", { class: "card unknown-filters", open: active > 0 },
    h("summary", {}, active ? `Filters (${count(active)} in use)` : "Filter by frequency, strength or shape"), form);
}

function rename(group, name) {
  edit({ title: "Name this group", body: field("Name", { name: "name", value: name, maxlength: 120, hint: "Leave blank to remove the name." }),
    onSave: ({ name: text }) => apply({ kind: "group_name", subject: group, value: text.trim() || null, was: name || null }) });
}

async function preview(ctx, group, action, omit, target, names, membership) {
  try {
    const current = ctx.version;
    const result = await put("/unknown/preview", { group, action, omit, target, membership, explained: including(ctx) });
    if (ctx.signal.aborted || !ctx.active() || ctx.version !== current) return;
    const tag = action === "tag";
    const status = h("p", { role: "status" });
    const destination = tag ? "once, without a rule" : target ? `into ${title(target, names)}` : "into a new group";
    const verb = { tag: "Tag", split: "Split", merge: "Merge" }[action];
    edit({ title: `${verb} preview`, body: [h("p", {}, `${verb} ${count(result.items)} from ${title(group, names)} ${destination}.`),
      tag && field("Tag", { name: "tag", required: true, maxlength: 120 }), status],
    onSave: async (data) => {
      if ((await get("/unknown", { group, explained: ctx.filters.explained }, ctx.signal)).membership !== membership) {
        ctx.changed(group);
        return;
      }
      const change = tag ? { kind: "tag", value: true, tag: data.tag } : { kind: "signal_group", value: result.target };
      const reply = await apply({ ...change, selection: result.selection }, status);
      if (!tag && reply.counts?.done && !ctx.signal.aborted && ctx.active()) ctx.go(links(ctx)({ group: result.target }));
    } });
  } catch (error) {
    if (error.code === "members_changed" && ctx.active()) ctx.changed(group);
    else toast(error.message);
  }
}

const shapes = {
  __proto__: null,
  carrier: "Strong central tone", constant_envelope: "Steady strength", sidebands: "Energy beside the main tone",
  noise_like: "Resembles noise", on_off: "Short pulses", ook: "Switches on and off",
  fsk: "Switches between frequencies", fm: "Frequency varies", am: "Strength varies",
};

// Let a list wrap between terms without changing the text used for an exact filter.
const terms = (text) => text.split(",").map((part, i) => [i > 0 && [",", h("wbr")], part]);

function groups(ctx, data, merge) {
  const here = links(ctx);
  return h("ul", { class: "cards" }, data.items.map((one) => {
    const { group, modulation } = one;
    const shape = modulation?.split(",").map((part) => shapes[part.trim().toLowerCase()]).filter(Boolean).join(" · ");
    const filter = modulation && anchor(terms(modulation),
      here({ ...ctx.filters, after: null, modulation }), { cls: "", aria: modulation });
    const frequency = one.freq_hz && mhz(one.freq_hz);
    const name = data.names[group];
    return h("li", { class: "card" },
      h("div", { class: "unknown-title" }, h("h2", {}, anchor(name || frequency || title(group, data.names),
        ctx.openGroup(group), { cls: "" })), h("span", { class: "quiet small" }, `${count(one.members)} ${one.members === 1 ? "reading" : "readings"}`)),
      name && frequency && h("b", {}, frequency), h("p", {}, shape || "Shape unclear"),
      h("div", { class: "acts small" }, one.repeating && h("span", { class: "tag" }, "Repeats"),
        one.structured && h("span", { class: "tag" }, "Clear pattern"),
        one.best_snr_db != null && `Peak ${shown(one.best_snr_db)} dB`),
      h("p", { class: "small quiet" }, full(one.t)), overlap(one),
      h("details", {}, h("summary", {}, "Latest measurements"),
        facts([["Group", group.slice(0, 8)], ...Object.entries(labels).map(([key, label]) =>
          [key === "modulation" && filter ? "Filter by modulation" : label,
          (key === "modulation" ? filter : one[key]) ?? "Not measured"])])),
      data.writable && merge && merge !== group &&
      button("Merge here", () => preview(ctx, merge, "merge", [], group, data.names, ctx.filters.membership?.[0])));
  }));
}

function difference(value) {
  if (value === undefined) return null;
  const text = typeof value === "boolean" ? (value ? "same" : "different") : `${value > 0 ? "+" : ""}${shown(value)}`;
  return h("small", { class: value === 0 || value === true ? "quiet" : "unknown-delta" }, text);
}

function table(data, select, openGroup) {
  const reference = data.reference;
  function row(one, extra = false) {
    const base = reference && identity(one) === identity(reference);
    return h("tr", { class: base && "unknown-base" }, select && h("td", {}, !extra && select(one)),
      h("th", { scope: "row" }, base && h("b", {}, "Reference burst"),
        one.key ? anchor(full(one.t), work(one), { cls: "" }) : full(one.t), overlap(one), one.noise && likelyNoise(one)),
      openGroup && h("td", {}, anchor(title(one.group, data.names), openGroup(one.group), { cls: "" })),
      Object.keys(labels).map((name) => h("td", {},
        name === "modulation" && one.modulation ? terms(one.modulation) : shown(one[name]),
        !base && difference(one.difference?.[name]))));
  }
  return h("div", { class: "card unknown-table" }, h("table", {},
    h("thead", {}, h("tr", {}, [select && "Keep", "Heard", openGroup && "Group", ...Object.values(labels)].filter(Boolean).map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, reference && !data.items.some((one) => identity(one) === identity(reference)) && row(reference, true),
      data.items.map((one) => row(one)))));
}

function review(ctx, data, group, out, saved) {
  const here = links(ctx);
  const ref = data.reference;
  const omit = new Map((saved?.omit || []).map((one) => [identity(one), one]));
  const back = saved?.back || [];
  let after = saved?.after;
  const run = (action) => preview(ctx, group, action, [...omit.values()], null, data.names, data.membership);
  const split = button("Split omitted", () => run("split"));
  const tag = button("Tag once", () => run("tag"), { cls: "main" });
  const status = h("span", { role: "status" });
  function remember() {
    status.textContent = omit.size ? `${count(omit.size)} omitted` : "All included";
    split.disabled = !omit.size;
    tag.disabled = omit.size === data.members;
    if (!ctx.active()) return;
    const unknown = { group, membership: data.membership, omit: [...omit.values()], back, after };
    history.replaceState({ ...history.state, unknown }, "");
  }
  const select = (one) => check("", { checked: !omit.has(identity(one)), "aria-label": `Keep ${full(one.t)}`, on: { change: (event) => {
    if (event.target.checked) omit.delete(identity(one));
    else omit.set(identity(one), publicItem(one));
    ++ctx.version;
    remember();
  } } });
  const rule = link("rules", { tab: "new", filters: { type: "unknown", kind: "signal", freq: ref.freq_hz, modulation: ref.modulation } });
  const body = h("div");
  let moving = false;
  function show(page) {
    async function go(next, earlier) {
      if (moving) return;
      moving = true;
      try {
        const reply = await get("/unknown", { group, after: next, explained: ctx.filters.explained }, ctx.signal);
        if (!body.isConnected) return;
        if (reply.membership !== data.membership) return ctx.changed(group);
        if (earlier) back.pop(); else back.push(after);
        after = next;
        show(reply);
        body.querySelector(`button[data-name="${earlier ? "Previous" : "Next"} members"]`)?.focus();
        if (!body.contains(document.activeElement)) body.querySelector("button, input, a")?.focus();
      } catch (error) { if (!ctx.signal.aborted) toast(error.message); }
      finally { moving = false; }
    }
    body.replaceChildren(h("div", { class: "acts" },
      back.length > 0 && button("Previous members", () => go(back.at(-1), true)),
      page.after && button("Next members", () => go(page.after, false)),
      h("p", { class: "quiet small" }, `Page ${count(back.length + 1)} · ${count(page.items.length)} of ${count(data.members)} readings. Differences are from the newest burst.`)),
    table(page, page.writable && select));
    remember();
  }
  out.append(h("div", {}, h("div", { class: "acts" }, h("h2", {}, title(group, data.names)),
    data.writable && anchor("Alert on similar signals", link("alerts", { tab: "family", filters: { group } })),
    data.writable && button("Name this group", () => rename(group, data.names[group])),
    anchor("Membership changes", here({ ...ctx.filters, view: "moves", group })), anchor("All groups", ctx.list("clear"))),
  data.writable && h("section", { class: "card unknown-actions" }, h("div", { class: "acts" },
    tag, split, status, anchor("Merge listed members", here({ merge: group, membership: data.membership })), anchor("Make a rule", rule)),
  h("p", { class: "quiet small" }, "Tag all checked members across pages once, or preview a rule for current and later signals using the reference frequency and modulation. Rules ignore hand picks.")),
  body));
  show(data);
}

function render(view, ctx) {
  const here = links(ctx);
  ctx.active = () => view.isConnected;
  const { group: [group] = [], merge: [merge] = [], view: [mode = "clear"] = [], from: [from] = [] } = ctx.filters;
  const ranked = mode === "clear" && !group;
  const origin = !group ? here(ctx.filters) : from?.startsWith("#/unknown?") ? from : here();
  const prior = parse(origin).filters;
  const criteria = Object.fromEntries(Object.keys(labels).map((name) => [name, prior[name]]));
  ctx.list = (view) => group && (prior.view?.[0] || "clear") === view ? origin : here({ view, ...criteria });
  ctx.openGroup = (group) => here({ group, from: origin === here() ? null : origin });
  const out = h("div");
  const choices = [["clear", "Groups"], ["signals", "Clear signals"], ["faint", "Faint energy"], ["moves", "Membership changes"]];
  view.append(...ctx.head("Review signals by likeness. Faint energy is listed separately."),
    tabs("Unknown signals", choices.map(([id, name]) => [name, ctx.list(id), mode === id])),
    h("section", { class: "unknown-body" }, !group && mode !== "moves" && filters(ctx, mode), out));
  ctx.version = 0;
  ctx.changed = (source) => {
    ++ctx.version;
    const again = button("Review current members", () => {
      history.replaceState({ ...history.state, unknown: null }, "");
      if (group === source) load(); else ctx.go(here({ group: source }));
    });
    out.replaceChildren(message("error", { title: "Group membership changed",
      text: "Check the current members and choose any omissions again before making a change.",
      actions: [again, anchor("All groups", ctx.list("clear"))] }));
    again.focus();
  };
  async function load() {
    const mine = ++ctx.version;
    redraw(() => out.replaceChildren(message("loading")));
    try {
      const reviewGroup = group && mode === "clear";
      const saved = reviewGroup && history.state?.unknown?.group === group ? history.state.unknown : null;
      const query = reviewGroup ? { group, after: saved?.after, explained: ctx.filters.explained } :
        { ...ctx.filters, view: ranked ? "groups" : mode === "signals" ? "clear" : mode };
      const data = await get("/unknown", query, ctx.signal);
      if (mine !== ctx.version || !ctx.active()) return;
      if (saved && data.membership !== saved.membership) return ctx.changed(group);
      redraw(() => {
        out.replaceChildren();
        if (data.loading) out.append(h("p", { role: "status" },
          "Results may be incomplete while recordings are being loaded or indexed.", button("Refresh", load)));
      });
      if (mode !== "faint" && mode !== "moves") {
        const total = data.explained.reduce((n, part) => n + part.count, 0);
        out.append(h("div", { class: "acts" },
          h("b", {}, `${count(total)} explained across all clear signals`),
          data.explained.map((part) => `${part.title} ${count(part.count)}`).join(" · "),
          anchor(including(ctx) ? "Hide explained" : "Show explained",
            here({ ...ctx.filters, after: null, explained: including(ctx) ? null : "1" }))),
          h("p", { class: "small quiet" }, "A known signal at the same time explains these, or they are lines without data that fit a clock or break off together. Each one says why. Their protocol remains unknown. Hidden readings stay out of group edits."));
      }
      if (mode === "faint") out.append(noiseLine(ctx, data.hidden));
      if (group && data.reference) return review(ctx, data, group, out, saved);
      if (merge) out.append(h("p", {}, "Choose the destination group. Preview before saving. ", anchor("Cancel", here({ group: merge }))));
      if (mode === "moves") out.append(h("p", {}, "Last replacement of each recording. ", group && anchor("Back to group", ctx.openGroup(group))));
      if (!data.items.length) out.append(message("empty", { title: "No matches on this page", text: data.after ? "Continue to older signals." : "Try another group or filter." }));
      else if (mode === "moves") out.append(h("ul", { class: "plain card" }, data.items.map((one) => h("li", {},
        anchor(title(one.group, data.names), ctx.openGroup(one.group), { cls: "" }), one.joined ? " · Joined · " : " · Left · ",
        full(one.t), h("small", {}, ` · ${one.recording} · ${one.key}`)))));
      else if (ranked) out.append(h("p", { class: "small quiet" },
        "Repeating signals come first, then clear patterns, higher peak strength and more matching bursts."), groups(ctx, data, merge));
      else out.append(table(data, null, mode === "signals" && ctx.openGroup));
      if (data.after) out.append(anchor(ranked ? "Next groups" : `Continue before ${full(data.through)}`, here({ ...ctx.filters, after: data.after })));
    } catch (error) {
      if (!ctx.signal.aborted && mine === ctx.version) out.replaceChildren(message("error", { text: error.message, actions: [button("Try again", load)] }));
    }
  }
  view.reload = load;
  editEvents.addEventListener("edited", () => { if (view.isConnected) load(); }, { signal: ctx.signal });
  load();
}

export default { title: "Unknown signals", styles: true, render, resume: (view) => view.reload() };
