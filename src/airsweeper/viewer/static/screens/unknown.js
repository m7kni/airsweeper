// Only the worker proposes families. A hand move follows the item through reprocessing.
import { link, parse } from "../core/address.js";
import { get } from "../core/api.js";
import { edit } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { apply, editEvents, publicItem, put } from "../core/editing.js";
import { redraw } from "../core/focus.js";
import { count, hz, mhz } from "../core/format.js";
import { anchor, button, check, facts, field, fieldErrors, tabs } from "../core/parts.js";
import { detailTarget, openResult, resultRow } from "../core/rows.js";
import { message } from "../core/states.js";
import { tableExport } from "../core/table_export.js";
import { dateOf, full, moment, moments, time, zoneLabel } from "../core/time.js";
import { toast } from "../core/toast.js";
import { HEIGHT, WIDTH, painter, tileReader } from "../core/waterfall.js";
import { faintKey } from "../panel/faint.js";
import { sourceLink } from "./sweep/sources.js";

const labels = {
  freq_hz: "Frequency (Hz)", bandwidth_hz: "Width (Hz)", seconds: "Length (s)", snr_db: "Strength (dB)",
  modulation: "Modulation", symbol_rate: "Symbols/s", deviation_hz: "Deviation (Hz)", repeat_seconds: "Repeat (s)",
};
const rf = { occupied_hz: "Occupied width", line_hz: "Spectral line spacing" };
const faintOnly = ["levels", "has_periodicity"];
const scopeFields = ["from", "to", "receiver"];
const lineHint = "Spectral line spacing (Hz): use a range such as 450..550 around the value you expect. A single number only matches exactly.";
const links = (ctx) => (filters, sort) => link("unknown", { sort, filters: { explained: ctx.filters.explained, noise: ctx.filters.noise, ...filters } });
const including = (ctx) => ctx.filters.explained?.[0] === "1" || !!ctx.filters.category?.[0];
const title = (id, names) => names[id] || `Group ${id.slice(0, 8)}`;
const shown = (n) => typeof n === "number" ? String(Number(n.toPrecision(8))) : n ?? "";
const db = (n) => n?.toFixed(1) ?? "";
const shownMeasure = (name, value) => name === "snr_db" ? db(value) : shown(value);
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
    anchor(showing ? "Hide likely noise" : "Show likely noise", links(ctx)({ ...ctx.filters, after: null, noise: showing ? null : "1" }, ctx.sort))),
  h("p", { class: "small quiet" }, "They are short, weak and barely stronger than the time around them. Some may be weak real signals. Hourly totals in the API still count them."));
}

// The API and saved addresses use Hz. Keep the same inclusive range syntax in MHz.
function frequency(value, scale) {
  return value?.split("..").map((part) => part.trim() ? Number((Number(part) * scale).toPrecision(15)) : "").join("..");
}

const local = (t) => t && Number.isFinite(Date.parse(t)) ? `${dateOf(t)}T${time(t).slice(0, 5)}` : "";

function instant(text, previous, last) {
  if (!text) return "";
  if (text === local(previous)) return previous; // Keep the exact instant of an unchanged bound.
  return new Date(moments(text).at(last ? -1 : 0) ?? moment(text)).toISOString();
}

function sortOptions(view) {
  const groups = view === "clear";
  return [["", groups ? "Ranked" : "Newest"],
    ...(groups ? [["members", "Most readings"], ["newest", "Newest"]] : []),
    ["peak", groups ? "Peak strength" : "Strength"],
    ["frequency", groups ? "Lowest frequency" : "Frequency"],
    ["bandwidth", groups ? "Narrowest bandwidth" : "Bandwidth"]];
}

function sorting(ctx, view) {
  const options = sortOptions(view);
  const name = view === "clear" ? "Sort groups" : "Sort this page";
  return h("div", { class: "acts unknown-sort" }, field(name, { name: "sort", options, value: ctx.sort,
    on: { change: ({ target }) => ctx.go(links(ctx)({ ...ctx.filters, after: null }, target.value)) } }));
}

function filters(ctx, view) {
  const here = links(ctx);
  const { merge, membership, category } = ctx.filters;
  const from = ctx.filters.from?.[0], to = ctx.filters.to?.[0];
  const problem = h("p", { role: "alert", class: "problem" });
  const errors = fieldErrors(problem);
  const form = h("form", { class: "unknown-form", on: { input: errors.edited, submit: (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(form));
    values.freq_hz = frequency(values.freq_hz, 1e6);
    values.from = instant(values.from, from, false);
    values.to = instant(values.to, to, true);
    if (values.from && values.to && Date.parse(values.from) >= Date.parse(values.to)) {
      errors.show("The start must be before the end.", form.elements.from, form.elements.to);
      form.elements.from.focus();
      return;
    }
    values.receiver = values.receiver.trim();
    for (const name of Object.keys(rf)) {
      const min = values[`${name}_min`].trim(), max = values[`${name}_max`].trim();
      delete values[`${name}_min`];
      delete values[`${name}_max`];
      values[name] = min || max ? `${min}..${max}` : "";
    }
    ctx.go(here({ view, merge, membership, category, ...values }, ctx.sort));
  } } }, h("div", { class: "unknown-fields" },
  field(`From (${zoneLabel()} time)`, { name: "from", type: "datetime-local", value: local(from) }),
  field(`Before (${zoneLabel()} time)`, { name: "to", type: "datetime-local", value: local(to) }),
  field("Receiver", { name: "receiver", value: ctx.filters.receiver?.[0], list: "unknown-receiver" }),
  Object.entries(labels).map(([name, label]) => {
    const value = ctx.filters[name]?.[0];
    const list = ["freq_hz", "modulation"].includes(name) ? `unknown-${name}` : null;
    return name === "freq_hz" ? field("Frequency (MHz)", { name, list, value: frequency(value, 1e-6) }) : field(label, { name, list, value });
  }), Object.entries(rf).flatMap(([name, label]) => {
    const [min, max = min] = (ctx.filters[name]?.[0] || "").split("..");
    return [field(`Min ${label.toLowerCase()} (Hz)`, { name: `${name}_min`, value: min, inputmode: "decimal",
      "aria-describedby": name === "line_hz" ? "unknown-line-hint" : undefined }),
      field(`Max ${label.toLowerCase()} (Hz)`, { name: `${name}_max`, value: max, inputmode: "decimal",
        "aria-describedby": name === "line_hz" ? "unknown-line-hint" : undefined })];
  }), view === "faint" && [field("Amplitude levels", { name: "levels", value: ctx.filters.levels?.[0] }),
    field("Measured periodicity", { name: "has_periodicity", value: ctx.filters.has_periodicity?.[0],
      options: [["", "Any"], ["1", "Has periodicity"], ["0", "No periodicity measured"]] })]),
  view !== "faint" && check("Repeating only", { name: "repeating", value: "1", checked: ctx.filters.repeating?.[0] === "1" }),
  problem, h("p", { id: "unknown-line-hint", class: "small quiet" }, lineHint, " Enter its ends in Min and Max."),
  h("div", { class: "acts" }, h("button", { type: "submit", class: "btn main" }, "Filter"),
    anchor("Reset", here({ view, merge, membership, category }, ctx.sort)),
    h("span", { class: "small quiet" }, "Use a number or range such as 10..30, or an exact modulation. Blank measurements never match.")));
  const active = [...Object.keys(labels), ...Object.keys(rf), ...scopeFields, ...(view === "faint" ? faintOnly : ["repeating"])]
    .filter((name) => ctx.filters[name]).length;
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

function statistics({ snr_quartiles: range, repeat_counts: bins, members }) {
  const measured = bins.reduce((sum, n) => sum + n, 0);
  const labels = ["<1 s", "1 to <10 s", "10 to <60 s", "≥60 s"];
  return h("div", { class: "small" },
    members > 1 && range && h("div", {}, `Middle 50%: ${range.map(db).join(" to ")} dB`),
    measured > 0 && h("div", {}, "Repeat interval · readings", labels.map((label, i) =>
      h("div", { class: "unknown-title" }, h("span", { class: "grow" }, label),
        h("meter", { min: 0, max: measured, value: bins[i], "aria-label": label }), count(bins[i])))));
}

// Share tiles between visible bursts from the same recording. Read one view at a time.
function previews(data, ctx) {
  ctx.stopPreviews?.();
  if (!data.spectra?.length) return () => null;
  const controller = new AbortController();
  const signal = AbortSignal.any([ctx.signal, controller.signal]);
  const sources = new Map(), places = new WeakMap();
  let queue = Promise.resolve();
  async function draw(canvas) {
    if (!canvas.isConnected || signal.aborted) return;
    const one = places.get(canvas);
    const path = `/recordings/${one.recording}/spectrum`;
    try {
      if (!sources.has(path)) {
        if (sources.size >= 4) sources.delete(sources.keys().next().value);
        sources.set(path, get(path, {}, signal).then((meta) => ({ meta, read: tileReader(path, meta) })));
      }
      const { meta, read } = await sources.get(path);
      const t = (Date.parse(one.t) - Date.parse(meta.start)) / 1000;
      const span = Math.max(1, one.seconds || 0, meta.levels[0].row_seconds * 8);
      const width = Math.max(10000, one.bandwidth_hz || 0, meta.levels[0].bin_hz * 16);
      const view = { t0: t - span / 2, t1: t + span, f0: one.freq_hz - width, f1: one.freq_hz + width };
      // Workbench painters may set a full-size backing store for high-DPI screens.
      const { width: pixels, height } = canvas;
      const paint = painter(canvas);
      canvas.width = pixels;
      canvas.height = height;
      canvas.getContext("2d").scale(pixels / WIDTH, height / HEIGHT);
      const settings = { palette: "Viridis", floor: meta.level_low, ceiling: meta.level_low + 200 * meta.level_step, contrast: 1 };
      if (await read(view, signal, (tile) => paint(tile, view, settings))) return;
    } catch {
      if (signal.aborted) return;
    }
    canvas.replaceWith(h("small", {}, "Waterfall unavailable"));
  }
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) if (entry.isIntersecting) {
      observer.unobserve(entry.target);
      queue = queue.then(() => draw(entry.target));
    }
  });
  ctx.stopPreviews = () => controller.abort();
  signal.addEventListener("abort", () => observer.disconnect(), { once: true });
  return (one, width) => {
    if (!one.freq_hz || !data.spectra?.includes(one.recording)) return null;
    const canvas = h("canvas", { width, height: Math.round(width * HEIGHT / WIDTH), role: "img",
      "aria-label": `Waterfall at ${mhz(one.freq_hz)}, ${full(one.t)}`, style: { "max-width": "100%" } });
    places.set(canvas, one);
    observer.observe(canvas);
    return canvas;
  };
}

function similar(ctx, data, one) {
  if (!data.waveforms?.some((item) => identity(item) === identity(one))) return null;
  const results = h("div", { class: "small", role: "status" });
  const find = button("Find similar waveforms", async () => {
    find.disabled = true;
    results.textContent = "Looking for similar shapes…";
    try {
      const { items } = await get("/unknown/similar", { recording: one.recording, key: one.key }, ctx.signal);
      results.replaceChildren(items.length ? "Similar shapes (unverified)" : "No other indexed shapes.");
      for (const item of items) results.append(h("div", {}, anchor(`${mhz(item.freq_hz)} · ${full(item.t)}`,
        link("compare", { filters: { key: one.key, recording: one.recording, other: item.key, second: item.recording } }))));
    } catch (error) {
      if (!ctx.signal.aborted) results.textContent = error.message;
    } finally {
      find.disabled = false;
    }
  });
  return h("div", {}, find, results);
}

function comparison() {
  const selected = new Map(), boxes = [];
  const status = h("div", { class: "acts", role: "status" }, "Choose two bursts to compare.");
  function choose(one) {
    const box = check("Compare", { "aria-label": `Compare ${mhz(one.freq_hz)} ${full(one.t)}`, on: { change: ({ target }) => {
      if (target.checked) selected.set(identity(one), one);
      else selected.delete(identity(one));
      const [a, b] = selected.values();
      for (const input of boxes) input.disabled = !!b && !input.checked;
      status.replaceChildren(b ? anchor("Compare A and B", link("compare", { filters: {
        key: a.key, recording: a.recording, other: b.key, second: b.recording,
      } })) : a ? "Choose one more burst." : "Choose two bursts to compare.");
    } } });
    boxes.push(box.querySelector("input"));
    return box;
  }
  return { choose, status };
}

function shapeBadges(one) {
  const badges = [one.occupied_hz != null && `Occupied width: ${hz(one.occupied_hz)}`,
    one.line_hz != null && `Spectral line spacing: ${shown(one.line_hz)} Hz`,
    one.levels != null && `Amplitude levels: ${one.levels}`];
  const { periodicity, fragment } = one.detail || {};
  if (periodicity) {
    const values = [periodicity.transition_hz != null && `transition ${shown(periodicity.transition_hz)} Hz`,
      periodicity.power_hz != null && `power ${shown(periodicity.power_hz)} Hz`,
      periodicity.interval_ms != null && `interval ${shown(periodicity.interval_ms)} ms`];
    badges.push(`Periodicity: ${values.filter(Boolean).join(", ")}`);
  }
  if (fragment) badges.push(fragment.protocol ? `${fragment.protocol.toUpperCase()} fragment (unverified)` : "Unverified fragment");
  return badges.some(Boolean) && h("div", { class: "acts small" }, badges.filter(Boolean).map((label) => h("span", { class: "tag" }, label)));
}

function groups(ctx, data, merge, previewBurst, compare) {
  const here = links(ctx);
  return h("ul", { class: "cards" }, data.items.map((one) => {
    const { group, modulation } = one;
    const shape = modulation?.split(",").map((part) => shapes[part.trim().toLowerCase()]).filter(Boolean).join(" · ");
    const filter = modulation && anchor(terms(modulation),
      here({ ...ctx.filters, after: null, modulation }, ctx.sort), { cls: "", aria: modulation });
    const frequency = one.freq_hz && mhz(one.freq_hz);
    const name = data.names[group];
    return h("li", { class: "card" },
      h("div", { class: "unknown-title" }, h("h2", {}, anchor(name || frequency || title(group, data.names),
        ctx.openGroup(group), { cls: "" })), h("span", { class: "quiet small" }, `${count(one.members)} ${one.members === 1 ? "reading" : "readings"}`)),
      name && frequency && h("b", {}, frequency), previewBurst(one, 256), h("p", {}, shape || "Shape unclear"),
      h("div", { class: "acts small" }, one.repeating && h("span", { class: "tag" }, "Repeats"),
        one.structured && h("span", { class: "tag" }, "Clear pattern"),
        one.best_snr_db != null && h("span", {}, `Peak ${db(one.best_snr_db)} dB`)),
      shapeBadges(one), statistics(one), h("p", { class: "small quiet" }, full(one.t)), overlap(one), compare.choose(one),
      similar(ctx, data, one),
      h("details", {}, h("summary", {}, "Latest measurements"),
        facts([["Group", group.slice(0, 8)], ...Object.entries(labels).map(([key, label]) =>
          [key === "modulation" && filter ? "Filter by modulation" : label,
          (key === "modulation" ? filter : one[key] != null ? shownMeasure(key, one[key]) : null) ?? "Not measured"])])),
      data.writable && merge && merge !== group &&
      button("Merge here", () => preview(ctx, merge, "merge", [], group, data.names, ctx.filters.membership?.[0])));
  }));
}

function difference(name, value) {
  if (value === undefined) return null;
  const text = typeof value === "boolean" ? (value ? "same" : "different") : `${value > 0 ? "+" : ""}${shownMeasure(name, value)}`;
  return h("small", { class: value === 0 || value === true ? "quiet" : "unknown-delta" }, text);
}

function table(data, ctx, select, openGroup) {
  const reference = data.reference;
  const previewBurst = previews(data, ctx);
  const compare = data.items.some((one) => one.key) && comparison();
  function row(one, extra = false) {
    const base = reference && identity(one) === identity(reference);
    const key = one.key ?? faintKey(one);
    const target = detailTarget({ key, rec: one.recording });
    const at = full(one.t);
    return resultRow(h("tr", { class: base && "unknown-base", "data-key": key }, select && h("td", {}, !extra && select(one)),
      h("th", { scope: "row" }, base && h("b", {}, "Reference burst"),
        h("button", { class: "btn link", type: "button", ...target, "aria-label": `Open details for ${at}`,
          on: { click: ({ currentTarget }) => openResult(currentTarget) } }, at), overlap(one), one.noise && likelyNoise(one),
        shapeBadges(one), previewBurst(one, 96), compare && compare.choose(one), similar(ctx, data, one)),
      openGroup && h("td", {}, anchor(title(one.group, data.names), openGroup(one.group), { cls: "" })),
      Object.keys(labels).map((name) => h("td", {},
        name === "modulation" && one.modulation ? terms(one.modulation) : shownMeasure(name, one[name]),
        !base && difference(name, one.difference?.[name])))));
  }
  const measurements = (one) => Object.fromEntries(Object.keys(labels).map((name) => [name, one[name] ?? null]));
  const rows = data.items.map((one) => ({ heard_at: one.t, ...measurements(one),
    ...(reference && { difference_from_reference: identity(one) !== identity(reference) && one.difference
      ? measurements(one.difference) : null }),
  }));
  const filename = reference ? "members" : openGroup ? "clear-signals" : "faint-energy";
  return h("div", {}, tableExport(`unknown-${filename}`, rows, {
    label: "Export unknown signal measurements",
    scope: reference ? "Member measurements on this page, without the pinned reference from another page"
      : "Measurements on this page, without group names or IDs",
  }), h("div", { class: "card unknown-table" }, compare && compare.status, h("table", {},
    h("thead", {}, h("tr", {}, [select && "Keep", "Heard", openGroup && "Group", ...Object.values(labels)].filter(Boolean).map((text) => h("th", { scope: "col" }, text)))),
    h("tbody", {}, reference && !data.items.some((one) => identity(one) === identity(reference)) && row(reference, true),
      data.items.map((one) => row(one))))));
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
    table(page, ctx, page.writable && select));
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

// Survey groups are read-only. Their numbers, signal keys and page boundaries belong to one import.
async function surveyGroups(ctx, out, version) {
  const { snapshot, number, after, member: [member] = [], visit } = ctx.filters;
  const data = await get("/unknown/survey", { snapshot, number, after }, ctx.signal);
  if (!ctx.active() || ctx.signal.aborted || version !== ctx.version) return;
  const saved = data.survey;
  if (!saved || saved.ungrouped == null) {
    out.replaceChildren(message("empty", { title: "No survey groups saved",
      text: saved ? "Import the survey again to include its groups." : "Import a survey to see its groups here." }));
    return;
  }
  const here = (params) => link("unknown", { filters: { view: "survey", snapshot: saved.snapshot, ...params } });
  const total = `${count(saved.total)} ${saved.total === 1 ? "group" : "groups"} · ${count(saved.ungrouped)} ungrouped`;
  out.replaceChildren(h("div", { class: "acts" }, h("b", {}, `Survey · ${full(saved.imported)} · ${total}`),
    number && anchor("All survey groups", here({})), snapshot && anchor("Latest survey", link("unknown", { filters: { view: "survey" } }))),
  h("p", { class: "quiet" }, "These signals look alike in the survey. They are separate from editable groups of recorded bursts."));
  if (!saved.total) out.append(h("p", {}, "No two unknown signals look alike."));
  out.append(h("div", { class: "cards" }, data.groups.map((g) => {
    const s = g.signature;
    const bursts = s.burst_s ? `${shown(1000 * s.burst_s)} ms${s.repeat_s ? ` every ${shown(s.repeat_s)} s` : ""}` : "Steady";
    const name = `Survey group ${g.number} · ${count(g.size)} signals`;
    return h("article", { class: "card" }, h("h2", {}, number ? name : anchor(name, here({ number: g.number }), { cls: "" })),
      facts([["Width", hz(s.occupied_hz)], ["Shape", s.waveform.map((w) => w.replaceAll("_", " ")).join(", ")],
        ["Bursts", bursts], ["Symbols/s", shown(s.line_hz)]]),
      !number && h("p", {}, g.frequencies.map((f) => mhz(f)).join(", "), g.size > g.frequencies.length && " and more"),
      g.signals && h("div", { class: "acts" }, g.signals.map((r) => anchor(`${mhz(r.hz)} · ${count(r.heard)} ${r.heard === 1 ? "visit" : "visits"}`,
        here({ number, after, member: r.key })))));
  })));
  if (data.after != null) out.append(anchor(number ? "Next signals" : "Next survey groups", here({ number, after: data.after })));
  if (!member || !data.groups[0]?.signals?.some((s) => s.key === member)) return;
  const history = await get(`/sweep/${saved.snapshot}/signals/${member}`, { after: visit }, ctx.signal);
  if (!ctx.active() || ctx.signal.aborted || version !== ctx.version) return;
  out.append(h("h2", {}, `Survey observations at ${mhz(history.signal.hz)}`),
    h("ul", {}, history.visits.map((v) => h("li", {}, sourceLink(saved.snapshot, v.recording),
      ` · ${full(v.at)} · ${v.radio} · ${mhz(v.hz)}`, v.snr_db != null && ` · ${v.snr_db.toFixed(1)} dB`))));
  if (history.after != null) out.append(anchor("Next observations", here({ number, after, member, visit: history.after })));
}

function render(view, ctx) {
  const here = links(ctx);
  ctx.active = () => view.isConnected;
  const { group: [group] = [], merge: [merge] = [], view: [mode = "clear"] = [], from: [from] = [] } = ctx.filters;
  const ranked = mode === "clear" && !group;
  const origin = !group ? here(ctx.filters, ctx.sort) : from?.startsWith("#/unknown?") ? from : here();
  const prior = parse(origin);
  const criteria = Object.fromEntries([...Object.keys(labels), ...Object.keys(rf), ...scopeFields]
    .map((name) => [name, prior.filters[name]]));
  ctx.list = (view) => {
    if (group && (prior.filters.view?.[0] || "clear") === view) return origin;
    const sort = sortOptions(view).some(([id]) => id === prior.sort) ? prior.sort : undefined;
    return here({ view, ...criteria,
      ...(view === "faint" && Object.fromEntries(faintOnly.map((name) => [name, prior.filters[name]]))),
      ...(["clear", "signals"].includes(view) && { category: prior.filters.category, repeating: prior.filters.repeating }) },
    ["clear", "signals", "faint"].includes(view) && sort);
  };
  ctx.openGroup = (group) => here({ group, explained: including(ctx) ? "1" : null, from: origin === here() ? null : origin });
  const out = h("div");
  const filterable = !group && mode !== "moves" && mode !== "survey";
  const choices = [["clear", "Groups"], ["survey", "Survey groups"], ["signals", "Clear signals"], ["faint", "Faint energy"], ["moves", "Membership changes"]];
  view.append(...ctx.head("Review signals by likeness. Faint energy is listed separately."),
    tabs("Unknown signals", choices.map(([id, name]) => [name, ctx.list(id), mode === id])),
    h("section", { class: "unknown-body" }, filterable && [sorting(ctx, mode), filters(ctx, mode)], out));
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
      if (mode === "survey") {
        await surveyGroups(ctx, out, mine);
        return;
      }
      const reviewGroup = group && mode === "clear";
      const saved = reviewGroup && history.state?.unknown?.group === group ? history.state.unknown : null;
      const query = reviewGroup ? { group, after: saved?.after, explained: ctx.filters.explained } :
        { ...ctx.filters, sort: ctx.sort, view: ranked ? "groups" : mode === "signals" ? "clear" : mode };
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
        const selected = ctx.filters.category?.[0];
        const showing = including(ctx) || selected;
        const categoryLink = (part) => {
          const words = `${part.title} ${count(part.count)}`;
          if (group || !part.category) return h("span", {}, words);
          const active = selected === part.category;
          const chip = anchor(words, here({ ...ctx.filters, after: null, explained: "1", category: active ? null : part.category }, ctx.sort), { cls: "btn pill" });
          if (active) chip.setAttribute("aria-current", "true");
          return chip;
        };
        out.append(h("div", { class: "acts unknown-explained" },
          h("b", {}, `${count(total)} explained across all clear signals`),
          data.explained.map(categoryLink),
          anchor(showing ? "Hide explained" : "Show explained",
            here({ ...ctx.filters, after: null, category: null, explained: showing ? null : "1" }, ctx.sort))),
          h("p", { class: "small quiet" }, "A known signal at the same time explains these, or they are lines without data that fit a clock or break off together. Each one says why. Their protocol remains unknown. Hidden readings stay out of group edits."));
      }
      if (filterable) for (const name of ["freq_hz", "modulation", "receiver"]) {
        const values = new Set(name === "receiver" ? data.receivers : data.items.map((one) => one[name]).filter(Boolean));
        out.append(h("datalist", { id: `unknown-${name}` }, [...values].map((v) =>
          h("option", { value: name === "freq_hz" ? v / 1e6 : v }))));
      }
      if (data.waveform_error) out.append(h("p", { role: "status" }, data.waveform_error));
      if (mode === "faint") out.append(noiseLine(ctx, data.hidden));
      if (group && data.reference) return review(ctx, data, group, out, saved);
      if (merge) out.append(h("p", {}, "Choose the destination group. Preview before saving. ", anchor("Cancel", here({ group: merge }))));
      if (mode === "moves") out.append(h("p", {}, "Last replacement of each recording. ", group && anchor("Back to group", ctx.openGroup(group))));
      if (!data.items.length) out.append(message("empty", { title: "No matches on this page", text: data.after ? "Continue to more results." : "Try another group or filter." }));
      else if (mode === "moves") out.append(h("ul", { class: "plain card" }, data.items.map((one) => h("li", {},
        anchor(title(one.group, data.names), ctx.openGroup(one.group), { cls: "" }), one.joined ? " · Joined · " : " · Left · ",
        full(one.t), h("small", {}, ` · ${one.recording} · ${one.key}`)))));
      else if (ranked) {
        const compare = comparison();
        out.append(h("p", { class: "small quiet" }, ctx.sort ? "Group order uses matching readings only." :
          "Recording groups: repeating signals come first, then clear patterns, higher peak strength and more matching bursts."),
          compare.status, groups(ctx, data, merge, previews(data, ctx), compare));
      } else out.append(table(data, ctx, null, mode === "signals" && ctx.openGroup));
      if (data.after) out.append(anchor(ranked ? "Next groups" : `Continue before ${full(data.through)}`, here({ ...ctx.filters, after: data.after }, ctx.sort)));
    } catch (error) {
      if (!ctx.signal.aborted && mine === ctx.version) out.replaceChildren(message("error", { text: error.message, actions: [button("Try again", load)] }));
    }
  }
  view.reload = load;
  editEvents.addEventListener("edited", () => { if (view.isConnected) load(); }, { signal: ctx.signal });
  load();
}

export default { title: "Unknown signals", styles: true, render, resume: (view) => view.reload() };
