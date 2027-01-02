// A snapshot owns its signal keys. Exact frequency is only a way into Search.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h, svg } from "../core/dom.js";
import { keepSortFocus, redraw } from "../core/focus.js";
import { count, hz, mhz, seconds } from "../core/format.js";
import { anchor, badge, button, check, facts, field, fieldErrors, note, tabs } from "../core/parts.js";
import { megahertz } from "../core/results.js";
import { message } from "../core/states.js";
import { tableExport } from "../core/table_export.js";
import { dateOf, full, time } from "../core/time.js";
import { referenceBands } from "./sweep/bands.js";
import { detectorHistory, snapshotChanges, snapshotControls, sortHeading } from "./sweep/history.js";
import { quiet } from "./sweep/quiet.js";
import { possibleMatches } from "../core/possible_matches.js";
import { sourceLink, sources } from "./sweep/sources.js";

const db = (v) => v == null ? "Unknown" : `${v.toFixed(1)} dB`;
const percent = (v) => v == null ? "Unknown" : `${+(v * 100).toFixed(2)}%`;
const width = (v) => v == null ? "Unknown" : hz(v);
const when = (v) => v ? h("time", { datetime: v, title: full(v) }, dateOf(v), h("br"), time(v)) : "Unknown";
const share = (r) => r.covered && r.heard != null ? `${r.heard}/${r.covered} · ${percent(r.heard / r.covered)}` : r.heard == null ? "Unknown" : `${r.heard} / unknown`;
const scan = (r) => r.scan === "main" ? "Main" : r.additional ? "Sensitive · new" : "Sensitive";
const difference = (r, a, b) => r.levels[a] == null || r.levels[b] == null ? "Unknown" : db(r.levels[a] - r.levels[b]);
// The events table includes routine frames. Keep them visible when following its link.
const search = (freq) => link("search", { filters: { freq, routine: "yes" } });
const label = (v) => v == null ? "Unknown" : count(v);

function table(name, headings, rows) {
  return h("div", { class: "sweep-scroll", tabindex: "0", role: "region", "aria-label": name },
    h("table", { "aria-label": name, class: "num" },
      h("thead", {}, h("tr", {}, headings.map((title) => typeof title === "string" ? h("th", { scope: "col" }, title) : title))),
      h("tbody", {}, rows.map((row) => h("tr", {}, row.map((value) => h("td", {}, value)))))));
}

function pages(offset, next, move) {
  return h("div", { class: "acts sweep-pages" },
    offset > 0 && button("Previous 50", () => move(Math.max(0, offset - 50))),
    next != null && button("Next 50", () => move(next)));
}

function harvestStatus(signal) {
  const summary = h("p", { role: "status" }, "Reading harvest load status…");
  const update = h("p", { role: "status" });
  const say = (node, text) => { if (node.textContent !== text) node.textContent = text; };
  let shown, timer, loading = false, requested = false;
  function later() {
    timer = setTimeout(() => document.hidden ? later() : read(), 5000);
  }
  async function read(apply = false) {
    if (signal.aborted) return;
    if (apply) requested = true;
    if (loading) return;
    clearTimeout(timer);
    loading = true;
    const { status } = await get("/harvest/status", {}, signal).catch(() => ({}));
    loading = false;
    if (signal.aborted) return;
    if (status) {
      // The UTC stamps have fixed precision. A replacement can keep the same count,
      // and queue changes by themselves need no announcement.
      const changed = shown && !requested && (status.loaded > shown.loaded ||
        status.last_loaded && (!shown.last_loaded || status.last_loaded > shown.last_loaded));
      if (!changed) shown = status;
      const when = shown.last_loaded ? `Last loaded ${full(shown.last_loaded)}` : "No results loaded yet";
      const recordings = `${count(shown.loaded)} recording${shown.loaded === 1 ? "" : "s"}`;
      say(summary, `${when} · ${recordings} loaded · ${count(shown.waiting)} waiting to load · ` +
        `${shown.hours.toFixed(2)} hours recorded`);
      say(update, changed ? "New harvest results are available." : "");
    } else {
      say(summary, "Harvest load status unavailable.");
      say(update, "");
    }
    requested = false;
    later();
  }
  signal.addEventListener("abort", () => clearTimeout(timer), { once: true });
  read();
  return h("section", {}, h("h3", {}, "Harvest results in the search copy"),
    note("From the shared harvest queue. Hours cover loaded recordings only."), summary, update,
    button("Refresh load status", () => read(true), { cls: "small" }));
}

function detectors(signal) {
  const list = h("div", {}, message("loading"));
  const stop = new AbortController();
  const active = AbortSignal.any([signal, stop.signal]);
  const box = inform("Detectors", h("div", { class: "sweep-detail" }, harvestStatus(active),
    h("p", {}, "Availability is for this viewer host. Benchmark marks describe published tests, not this sweep."), list));
  box.classList.add("sweep-box");
  box.addEventListener("close", () => stop.abort());
  get("/detectors", {}, active).then(({ types }) => {
    const rows = h("div", { class: "sweep-detectors" });
    const show = (text) => {
      const found = types.filter((r) => [r.label, r.family, ...r.detectors].join(" ").toLowerCase().includes(text.trim().toLowerCase()));
      rows.replaceChildren(found.length ? table("Detector status", ["Signal", "Available", "Detector", "Benchmark", "Tested"],
        found.map((r) => [r.label, r.available ? "Yes" : r.missing.length ? `Needs ${r.missing.join(", ")}` : "No",
          r.detectors.join(", ") || r.reason || (r.recognition === "none" ? "Not implemented" : "Group of types"),
          !r.detectors.length ? "Not applicable" : r.experimental ? "Experimental" : r.weak ? "Weak" : "Good",
          ({ synthetic: "Invented signals", real: "Real and invented signals", untested: "Not tested" })[r.tested] || r.tested])) :
        note("No matching detectors."));
    };
    list.replaceChildren(field("Find a signal or detector", { type: "search", name: "detector", on: { input: (e) => show(e.target.value) } }), rows);
    show("");
  }).catch((error) => list.replaceChildren(note(error.message)));
}

function register(freq, signal, type) {
  const list = h("div", { role: "status", tabindex: "-1" });
  const ask = button("Check Ofcom register", async () => {
    if (ask.hasAttribute("aria-disabled")) return;
    ask.setAttribute("aria-disabled", "true");
    try {
      // The survey stores a display name, but the register expects a known taxonomy ID.
      const known = type ? await get("/detectors", {}, signal).catch(() => null) : null;
      const matches = known?.types.filter((r) => r.id === type || r.label === type);
      const id = matches?.length === 1 ? matches[0].id : undefined;
      const { dated, possible_users: users, attribution } = await get("/register", { hz: freq, type: id }, signal);
      if (signal.aborted) return;
      list.replaceChildren(note(dated ? `Register dated ${dated}. A licence does not identify a signal.` : "No register available."),
        users.length ? table("Possible users", ["Organisation", "Licence", "Frequency"],
          users.map((r) => [r.name || "Not published", r.licence, mhz(r.hz)])) : dated ? "No matching licences." : "",
        attribution ? h("p", { class: "small quiet" }, attribution) : "");
      if (document.activeElement === ask) list.focus();
      ask.disabled = true;
    } catch (error) {
      if (!signal.aborted) list.textContent = error.message;
    } finally {
      ask.removeAttribute("aria-disabled");
    }
  }, { cls: "small" });
  return h("div", {}, ask, list);
}

function events(freq, signal, type) {
  const results = h("div", { role: "status" }, "Reading events…");
  get("/sweep/events", { hz: freq }, signal).then(({ events, more }) => {
    results.replaceChildren(events.length ?
      table("Individual events", ["Time", "Type", "Kind", "Check", "Radio", "Level", "Width"],
        events.map((r) => [when(r.t), r.type || "Unknown", r.kind, r.unconfirmed ? "Unconfirmed" : r.checked, r.radio || "Unknown", db(r.level_db), width(r.bandwidth_hz)])) :
      "No events at this exact frequency in the search copy. Coverage may be incomplete.",
      more ? h("small", {}, "Showing the latest 20 events.") : "");
  }).catch((error) => { results.textContent = error.message; });
  return h("section", { class: "sweep-events" },
    h("h3", {}, `Events at ${mhz(freq)}`),
    h("p", { class: "quiet" }, "These are individual events in the search copy. A shared frequency does not prove a shared source. ",
      h("a", { href: search(freq) }, "Open in Search")), results, register(freq, signal, type));
}

function identificationWarnings(r, detail = false) {
  const disputed = r.disputed && (r.rivals?.length ?
    `Disputed identification: ${r.rivals.join(", ")}` : "Disputed identification");
  return [disputed,
    r.suspect && (detail ? `Possible receiver interference: ${r.suspect}` : "Possible receiver interference"),
    r.possible_overload && (detail ? "Clipped capture only. This signal may be an overload product." : "Possible overload product"),
    r.capped && "An experimental detector limited a reading to likely",
    r.hint && `Possible type only: ${r.hint}`].filter(Boolean);
}

function observation({ at, radio, detail: d }) {
  const m = d.measurements;
  return h("details", {},
    h("summary", {}, `${full(at)} · ${radio} · ${d.type || "Unidentified"} · ${d.certainty}`,
      d.disputed && " (disputed)"),
    d.rivals.length > 0 && h("p", {}, "Rival names: ", d.rivals.join(", ")),
    d.doubt && note(d.doubt),
    d.possible_overload && note("Capture clipped. This observation may be an overload product."),
    d.capped && note("The detector is experimental. Confidence is limited to likely."),
    d.hint && note(`Possible type only: ${d.hint}`),
    !d.examined && note("This observation was not examined."),
    facts([["Frequency", mhz(d.hz)], ["SNR", db(d.snr_db)], ["On air", percent(d.duty)],
      ["Bursts", count(d.bursts)], ...m ? [
        ["Occupied width", width(m.occupied_hz)], ["Burst length", seconds(m.burst_s)],
        ["Repeat interval", seconds(m.repeat_s)], ["Deviation", width(m.deviation_hz)],
        ["Levels", label(m.levels)], ["Carrier fraction", percent(m.carrier_fraction)],
        ["Envelope variation", m.envelope_cv], ["Spectral line", width(m.line_hz)],
        ["Line strength", db(m.line_db)], ["Shape", m.waveform.map((s) => s.replaceAll("_", " ")).join(", ")],
      ] : []]),
    d.findings.length > 0 && table("Detector readings", ["Detector", "Name", "Certainty", "Score"],
      d.findings.map((f) => [f.detector, f.failed ? "Failed" : f.type || "No name",
        f.certainty || "Unknown", f.score?.toFixed(2) ?? "Unknown"])));
}

function observations(url, signal) {
  const rows = h("div", { tabindex: "-1" });
  const more = button("Show observations", async () => {
    if (more.hasAttribute("aria-disabled")) return;
    more.setAttribute("aria-disabled", "true");
    try {
      const page = await get(url, { after }, signal);
      if (signal.aborted) return;
      const added = page.observations.map(observation);
      rows.append(...added);
      if (!after && !added.length) rows.append(note("No individual readings were saved."));
      if (document.activeElement === more) (added[0]?.querySelector("summary") || rows).focus();
      after = page.after;
      if (after == null) more.remove();
      else more.textContent = "More observations";
    } catch (error) {
      if (!signal.aborted) rows.append(note(error.message));
    } finally {
      more.removeAttribute("aria-disabled");
    }
  });
  let after = 0;
  return h("section", {}, h("h3", {}, "Individual observations"), rows, more);
}

function detail(key, root, signal) {
  const body = h("div", { class: "sweep-detail", tabindex: "-1" });
  const box = inform("Signal history", body);
  box.classList.add("sweep-box");
  const stop = new AbortController();
  box.addEventListener("close", () => stop.abort());
  const active = AbortSignal.any([signal, stop.signal]);
  async function load(id, offset = 0, pagerName) {
    // Park focus before removing the control. Only move it again if it is still here.
    if (body.contains(document.activeElement)) body.focus({ preventScroll: true });
    body.replaceChildren(message("loading"));
    try {
      const data = await get(`${root}/signals/${id}`, { offset }, active);
      if (!box.open || active.aborted) return;
      const r = data.signal;
      const warnings = identificationWarnings(r, true);
      const heading = h("h2", { tabindex: "-1" }, `${mhz(r.hz)} · ${r.type}`);
      const visits = h("h3", { tabindex: "-1" }, "Visits when heard");
      const pager = pages(offset, data.next, (at) => load(id, at, at < offset ? "Previous 50" : "Next 50"));
      body.replaceChildren(
        heading,
        ...(warnings.length ? [note(warnings.map((warning) => h("div", {}, warning)))] : []),
        anchor("Tune live", link("live", { filters: { hz: r.hz } }), { cls: "btn small" }),
        facts([["Scan", scan(r)], ["Band", r.band || "Unknown"], ["Confidence", r.confidence || "Unknown"],
          ["How it was named", r.method || "Unknown"], ["Check", r.checked || "Not recorded"],
          ["First heard", r.first_t && full(r.first_t)], ["Last heard", r.last_t && full(r.last_t)],
          ["Visits heard", share(r)], ["Width", width(r.width_hz)],
          ...Object.entries(r.levels).map(([name, value]) => [name, db(value)])]),
        visits,
        data.visits.length ? table("Visits when heard", ["Source", "Started", "Calls", "Radio", "Stage", "Length", "Frequency", "Level", "On air", "Width", "Gain", "SNR", "Type", "Confidence"],
          data.visits.map((v) => [sourceLink(root.split("/").at(-1), v.recording), when(v.at), possibleMatches(v, active) || "Bounds unknown", v.radio, v.stage, seconds(v.seconds), mhz(v.hz), db(v.level_db),
            percent(v.duty), width(v.width_hz), v.gain ?? "Unknown", db(v.snr_db), v.type, v.confidence])) :
          note("No individual visits were saved for this result."),
        pager,
        h("h3", {}, "Neighbours within 150 kHz"),
        data.neighbours.length ? h("div", { class: "acts" }, data.neighbours.map((n) =>
          button(`${mhz(n.hz)} · ${n.type} (${n.scan})`, () => load(n.key), { cls: "small" }))) : "No neighbours recorded.",
        observations(`${root}/signals/${id}/observations`, active),
        events(r.hz, active, r.type));
      box.scrollTop = 0;
      if (document.activeElement === body) {
        const target = pagerName ? pager.querySelector(`[data-name="${pagerName}"]`) || pager.firstElementChild || visits : heading;
        target.focus();
      }
    } catch (error) {
      if (!box.open || active.aborted) return;
      const problem = note(error.message);
      problem.tabIndex = -1;
      body.replaceChildren(problem);
      if (document.activeElement === body) problem.focus();
    }
  }
  load(key);
}

const density = (n) => n === 0 ? 0 : n === 1 ? 27 : n < 5 ? 55 : 90;

function heatmap(bands, start, step, selected, choose) {
  const strips = [];
  for (let i = 0; i < bands.length; i += 32) {
    const cells = bands.slice(i, i + 32);
    const buttons = cells.map(([index, name, n]) => h("button", {
      type: "button", "aria-label": name, "aria-pressed": String(index === selected),
      title: name, tabindex: "-1", style: { "--shade": `${density(n)}%` },
      on: { click: () => choose(index === selected ? undefined : index) },
    }));
    const middle = Math.floor(cells.length / 2);
    const tick = (at, props) => h("span", props, mhz(start + (i + at) * step));
    strips.push(h("div", {}, h("div", { class: "sweep-band-ticks num small" }, tick(0),
      middle > 0 && tick(middle, { class: "sweep-band-middle", style: { "--at": `${100 * middle / cells.length}%` } }),
      tick(cells.length)), h("div", { class: "sweep-bands", style: { "--cells": cells.length } }, buttons)));
  }
  return h("div", { role: "group", "aria-label": "Band heatmap" },
    h("div", { class: "sweep-heatmap" }, strips),
    h("div", { class: "acts small sweep-legend" }, "Signals per band cell:",
      [[0, "0 signals"], [1, "1"], [2, "2 to 4"], [5, "5 or more"]].map(([n, text]) =>
        h("span", {}, h("i", { "aria-hidden": "true", style: { "--shade": `${density(n)}%` } }), text))));
}

// Keep the gaps between recorded bins. The full sweep uses one peak per
// display column, while the zoom reads every bin in one cell.
function spectrum({ low_hz: start, cell_hz: step }, cells, selected, choose, signal) {
  if (!cells.length) return note("No spectrum was stored.");
  const zoomed = selected != null;
  const visible = zoomed ? cells.filter((r) => r.cell === selected) : cells;
  const first = selected ?? 0;
  const size = zoomed ? 1 : cells.at(-1).cell + 1;
  const left = start + first * step;
  const bottom = h("output", { class: "small quiet", "aria-live": "off" }, visible.length ?
    "Point at the trace or use the arrow keys to read a bin." : "Choose another band or return to the whole sweep.");
  const plot = svg("svg", { viewBox: "0 0 1024 112", preserveAspectRatio: "none", "shape-rendering": "crispEdges", role: "img",
    "aria-label": "Strongest level over the noise floor in dB. Ticks along the bottom mark bins with signals." });
  // Never draw more columns than we have bins. Otherwise even a full trace has holes.
  const bins = size * 128;
  const columns = Array.from({ length: Math.min(bins, 1024) }, () => ({ top: null, n: 0 }));
  for (const c of visible) c.trace.forEach((value, i) => {
    const col = columns[Math.floor(((c.cell - first) * 128 + i) * columns.length / bins)];
    if (value != null) col.top = Math.max(col.top ?? value, value);
    col.n += c.markers[i];
  });
  const high = Math.max(10, ...columns.map((r) => Math.ceil((r.top ?? 0) / 10) * 10));
  const low = Math.min(0, ...columns.map((r) => Math.floor((r.top ?? 0) / 10) * 10));
  const w = 1024 / columns.length;
  const path = (key, colour) => svg("path", { fill: colour, d: columns.map((r, i) => {
    if (key === "mark") return r.n ? `M${i*w} 104h${w}v7h-${w}Z` : "";
    if (r.top == null) return "";
    return `M${i*w} 100v-${Math.max(1, (r.top - low) * 98 / (high - low))}h${w}V100Z`;
  }).join(" ") });
  plot.append(path("peak", "var(--s1)"), path("mark", "var(--s2)"));
  const fraction = (event) => {
    const rect = plot.getBoundingClientRect();
    return Math.min(0.999999, Math.max(0, (event.clientX - rect.left) / rect.width));
  };
  const reading = (i) => {
    const { top, n } = columns[i];
    const span = size * step / columns.length;
    return `${mhz(Math.round(left+i*span))} to ${mhz(Math.round(left+(i+1)*span))} · ${top == null ? "No trace" : db(top)} · ${n} signals`;
  };
  // The native range handles keyboard steps and limits. The SVG keeps pointer zoom.
  const bin = h("input", { type: "range", min: 0, max: columns.length - 1, value: 0,
    "aria-label": "Trace bin", "aria-valuetext": reading(0) });
  const cursor = svg("rect", { width: Math.max(2, w), height: 102, fill: "var(--ink)" });
  function inspect() {
    if (!cursor.parentNode) plot.append(cursor);
    const i = bin.valueAsNumber;
    cursor.setAttribute("x", i * w);
    bottom.textContent = reading(i);
    bin.setAttribute("aria-valuetext", bottom.textContent);
  }
  bin.addEventListener("focus", inspect);
  bin.addEventListener("input", inspect);
  plot.addEventListener("pointermove", (event) => {
    bin.valueAsNumber = Math.floor(fraction(event) * columns.length);
    inspect();
  });
  plot.addEventListener("click", (event) => choose(zoomed ? undefined : Math.floor(fraction(event) * size)));
  const byIndex = new Map(cells.map((c) => [c.cell, c]));
  const bands = Array.from({ length: cells.at(-1).cell + 1 }, (_, i) => {
    const c = byIndex.get(i);
    const n = c?.markers.reduce((a,b) => a+b, 0) || 0;
    const name = `${mhz(start + step*i)} to ${mhz(start+step*(i+1))} · ${n} signals${c?.trace.some((v) => v != null) ? "" : " · no trace"}`;
    return [i, name, n];
  });
  const select = field("Zoom to band", { name: "cell", value: selected ?? "",
    options: [["", "Whole sweep"], ...bands.map(([i, name]) => [i, name])],
    on: { change: (event) => choose(event.target.value || undefined) } });
  return h("section", { class: "card sweep-spectrum" },
    h("div", { class: "acts" }, h("h2", { class: "grow" }, "Strongest trace"),
      h("span", { class: "small" }, visible.length ? `${low} to ${high} dB above the floor` : "No trace was saved for this band."),
      zoomed && button("Whole sweep", () => choose(undefined), { cls: "small" })),
    h("div", { class: "sweep-trace" }, bin, plot), h("div", { class: "acts num small" }, mhz(left), h("span", { class: "grow center" }, bottom), mhz(left + size * step)),
    heatmap(bands, start, step, selected, choose),
    h("div", { class: "controls" }, select, h("p", { class: "small quiet grow" },
      "Ticks along the bottom of the trace mark signals. Gaps mean no trace was saved. See Zoom to band for exact counts. Both views include hidden results.")),
    referenceBands(left, left + size * step, signal, table));
}

function filters(params, radios, url) {
  const form = h("form", { class: "controls sweep-filters" });
  const pick = (name, title, options) => field(title, { name, options, value: params[name] });
  const radioOptions = radios.map((name) => [name, name]);
  const problem = h("span", { class: "problem", role: "alert", hidden: true });
  const errors = fieldErrors(problem);
  form.addEventListener("change", errors.edited);
  form.append(field("Type, method, band or MHz", { name: "q", type: "search", value: params.q, maxlength: 100 }),
    pick("scan", "Scan", [["", "Both, without repeats"], ["main", "Main"], ["sensitive", "Sensitive"],
      ["new", "Only new from sensitive"], ["compare", "Side by side"]]),
    pick("kind", "Kind", [["", "All kinds"], ["mesh", "Mesh and LoRa"], ["digital", "Digital voice"],
      ["data", "Data and pagers"], ["home", "Remotes and sensors"], ["analogue", "Analogue voice"], ["carrier", "Carriers"]]),
    pick("confidence", "Confidence", [["", "Any"], ["decoded", "Decoded"], ["measured", "Measured"], ["likely", "Likely"], ["unknown", "Unknown"]]),
    pick("checked", "Check", [["", "Any"], ["passed", "Passed"], ["failed", "Failed"], ["none", "No check"], ["missing", "Not recorded"]]),
    pick("radio", "Heard by", [["", "Any radio"], ["several", "Several radios"], ...radios.map((r) => [`only:${r}`, `Only ${r}`])]),
    check("Include unidentified signals and interference", { name: "hidden", value: "show", checked: params.hidden === "show" }),
    h("button", { class: "btn main" }, "Apply"), anchor("Clear", link("sweep"), { cls: "btn link" }), problem);
  if (radios.length > 2) form.append(pick("a", "First radio", radioOptions), pick("b", "Second radio", radioOptions));
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    errors.clear();
    const values = Object.fromEntries(new FormData(form));
    if (values.a && values.a === values.b) return errors.show("Choose two different radios.", form.elements.a, form.elements.b);
    const next = url({ ...values, hidden: values.hidden });
    form.reset();
    location.hash = next;
  });
  return form;
}

function signals(rows, root, ctx, p, url, radios, compact) {
  if (!rows.length) return note("No signals match. Try a wider band or clear the filters.");
  const sort = (name, text) => sortHeading(name, text, p.order, url, compact || "signals", "order");
  const pair = [p.a, p.b].filter(Boolean);
  const headings = [sort("frequency", "MHz"), sort("type", "Type"), sort("confidence", "Confidence"),
    sort("check", "Check"), sort("share", "Visits"), sort("first", "First heard"), sort("last", "Last heard"),
    sort("width", "Width"), ...pair.map((name, i) => sort(i ? "b" : "a", name)),
    ...(p.b ? [sort("difference", "First − second")] : []), sort("duty", "On air"),
    sort("band", "Band"), sort("method", "Method")];
  const cells = rows.map((r) => [
    button(mhz(r.hz).replace(" MHz", ""), () => detail(r.key, root, ctx.signal), { cls: "link small", aria: `History of ${r.type} at ${mhz(r.hz)}` }),
    h("div", { class: "sweep-type" }, h("a", { href: url({ type: r.type }) }, r.type), h("small", {}, scan(r)),
      identificationWarnings(r).map((warning) => h("small", {}, warning))),
    r.confidence ?? "Unknown", r.checked ?? "Not recorded", share(r), when(r.first_t), when(r.last_t), width(r.width_hz),
    ...pair.map((name) => Object.hasOwn(r.levels, name) ? db(r.levels[name]) : "No hit"),
    ...(p.b ? [difference(r, p.a, p.b)] : []), percent(r.duty), r.band ?? "Unknown", r.method ?? "Unknown",
  ]);
  // Keep all receiver names visible even when comparing just two of them.
  if (radios.length > pair.length) {
    headings.splice(4, 0, "Heard by");
    rows.forEach((r, i) => cells[i].splice(4, 0, Object.keys(r.levels).join(", ") || "Unknown"));
  }
  const exported = rows.map(({ hz, type, scan, additional, confidence, checked, heard, covered, first_t,
    last_t, width_hz, levels, duty, band, method, disputed, possible_overload, capped }) => ({ hz, type, scan, additional,
    confidence, checked, heard, covered, first_t, last_t, width_hz, levels, duty, band, method, disputed, possible_overload, capped }));
  return [table(compact || "Signals found", headings, cells),
    tableExport(`sweep-${compact ? compact.toLowerCase().replaceAll(" ", "-") : "signals"}`, exported)];
}

function curve(rows) {
  if (!rows.length) return note("No first hearings were dated.");
  const start = Date.parse(rows[0].at);
  const end = Date.parse(rows.at(-1).at);
  const total = rows.at(-1).finds;
  const line = rows.map((r) => `H${(Date.parse(r.at) - start) / (end - start || 1) * 980}V${154 - r.finds / total * 150}`).join("");
  const plot = svg("svg", { viewBox: "0 0 980 160", role: "img", "aria-label": `${count(total)} dated finds over time` },
    svg("path", { d: `M0 154${line}H980`, stroke: "var(--s1)", "stroke-width": 3, fill: "none" }));
  return h("section", { class: "card" }, h("h2", {}, `${count(total)} dated finds`),
    h("p", { class: "quiet" }, "Cumulative first visits in both scans, including hidden results. Repeats from the sensitive scan are excluded."),
    plot, h("div", { class: "acts" }, full(rows[0].at), h("span", { class: "grow" }), full(rows.at(-1).at)),
    h("details", {}, h("summary", {}, "First hearings over time"), table("New finds", ["Up to", "Total finds"],
      rows.map((r) => [full(r.at), count(r.finds)]))), tableExport("sweep-new-finds", rows));
}

function compare(rows, radios, p, url) {
  if (radios.length < 2) return note("Only one radio was recorded.");
  const options = radios.map((r) => [r, r]);
  const pick = (name, other, title) => field(title, { options, value: p[name], name,
    on: { change: ({ target }) => { location.hash = url({ [name]: target.value, [other]: target.value === p[other] ? p[name] : p[other] }); } } });
  const scale = Math.max(1, ...rows.map((r) => Math.abs(r.difference_db)));
  const sort = (name, text) => sortHeading(name, text, p.table_order, url, "comparison");
  return h("section", { class: "card" },
    h("div", { class: "controls" }, pick("a", "b", "First radio"), pick("b", "a", "Second radio")),
    h("p", { class: "quiet" }, "Median difference in mean level above the floor, first minus second. The visits may be at different times. At least two shared bins need a level over 10 dB on either radio."),
    rows.length ? table("Receiver differences", [sort("centre", "Centre"), sort("bins", "Bins"), sort("difference", "Difference"), "Stronger radio"],
      rows.map((r) => [mhz(r.centre_hz), r.bins, db(r.difference_db), r.difference_db == null ? "Too few bins" :
        h("div", { class: "acts" }, h("i", { class: "sweep-bar", style: { width: `${40*Math.abs(r.difference_db)/scale}%`,
          background: r.difference_db > 0 ? "var(--s1)" : "var(--s2)" } }), r.difference_db === 0 ? "Equal" : r.difference_db > 0 ? p.a : p.b)])) :
      note("No shared trace for these radios."),
    tableExport("sweep-radio-comparison", rows.map((r) => ({ ...r, first_radio: p.a, second_radio: p.b }))));
}

function outcomes(data, url) {
  const { position, total, centre_hz, radio, start_t, not_examined, outcomes: rows } = data;
  const jump = (slice) => url({ slice }, "outcomes");
  const controls = h("form", { class: "controls", on: { submit(event) {
    event.preventDefault();
    location.hash = jump(event.target.elements.slice.value);
  } } }, field("Slice number", { type: "number", name: "slice", value: position, min: 1, max: total, required: true }),
    h("button", { class: "btn" }, "Go to slice"),
    position > 1 && anchor("Previous slice", jump(position - 1)),
    position < total && anchor("Next slice", jump(position + 1)));
  return h("section", { class: "card" },
    h("h2", {}, `Slice ${count(position)} of ${count(total)} · ${mhz(centre_hz)} · ${radio}`),
    h("p", {}, `${start_t ? full(start_t) : "Start unknown"} · Candidates not examined: ${label(not_examined)}`), controls,
    rows.length ? h("div", {},
      h("div", { class: "acts sweep-info" }, ["failed", "disabled", "ran", "not examined"].map((state) =>
        badge(`${count(rows.filter((r) => r.state === state).length)} ${state}`))),
      h("p", { class: "quiet" }, "Count shows faults for failed detectors and findings for those that ran. A run with no findings is inferred from the saved analysis. Not examined means no evidence of a check."),
      table("Detector outcomes", ["Detector", "Stage", "State", "Count", "Fault"], rows.map((r) =>
        [r.detector, r.stage, r.state, count(r.count), r.fault || "None"])),
      tableExport("sweep-slice-outcomes", rows.map((r) => ({ position, ...r })))) :
      note("No detector outcomes were saved. Import the survey again to include them."));
}

function slices(data, radios, p, url) {
  const pick = field("Slice receiver", { name: "receiver", value: p.receiver,
    options: [["", "All receivers"], ...radios.map((r) => [r, r])],
    on: { change: ({ target }) => {
      const receiver = target.value;
      // Back restores this exact control with its original rows.
      target.value = p.receiver || "";
      location.hash = url({ receiver });
    } } });
  const clipped = (v) => v == null ? "Unknown" : v > 0 && v < 0.00001 ? "<0.001%" : `${+(100 * v).toFixed(3)}%`;
  const sort = (name, text) => sortHeading(name, text, p.table_order, url, "slices");
  return h("section", { class: "card" },
    h("div", { class: "controls" }, pick, h("h2", {}, `${count(data.total)} slices · ${count(data.visits)} visits`)),
    h("p", { class: "quiet" }, "Visits with the same receiver, centre and usable width share a row. Floor and gain are averages. Clipping is the highest share of clipped samples. Disabled lists detectors switched off on any visit."),
    data.slices.length ? table("Survey slices", [sort("centre", "Centre"), sort("radio", "Receiver"), sort("width", "Usable width"),
      sort("visits", "Visits"), sort("seconds", "Seconds"), sort("floor", "Floor"), sort("gain", "Gain"), sort("clip", "Clipped"),
      sort("not-examined", "Not examined"), "Disabled"],
      data.slices.map((r) => [mhz(r.centre_hz), r.radio, width(r.usable_hz), label(r.visits), label(r.seconds), db(r.floor_db), db(r.gain),
        clipped(r.clip), label(r.not_examined), r.turned_off == null ? "Unknown" : r.turned_off.join(", ") || "None"])) :
      note("No slices on this page."), tableExport("sweep-slices", data.slices));
}

function plan(rows, p, url) {
  if (!rows.length) return note("No plan rows were saved.");
  const sort = (name, text) => sortHeading(name, text, p.table_order, url, "plan");
  return h("section", { class: "card" }, h("h2", {}, "Visits done"),
    h("p", { class: "quiet" }, "Analysed visits against the plan saved with this sweep. Lost time is unknown where it was never measured."),
    table("Sweep plan", [sort("centre", "Centre"), sort("radio", "Radio"), sort("stage", "Stage"), sort("start", "Started"),
      sort("seconds", "Length"), sort("lost", "Lost time"), sort("done", "Done / planned")],
      rows.map((r) => [mhz(r.centre_hz), r.radio, r.stage, when(r.start_t), seconds(r.seconds),
        r.lost == null ? "Unknown" : seconds(r.lost), `${label(r.done)} / ${label(r.planned)}`])), tableExport("sweep-plan", rows));
}

function lookup(p, ctx) {
  const problem = h("p", { class: "problem", role: "alert" });
  const input = field("Exact frequency in MHz", { name: "freq", inputmode: "decimal", value: p.hz && Number(p.hz)/1e6, required: true });
  return h("form", { class: "controls sweep-lookup", on: { submit(event) {
    event.preventDefault();
    try {
      const value = megahertz(event.target.elements.freq.value);
      if (value >= 1e15) throw new Error("Choose a lower frequency.");
      event.target.reset();
      ctx.go(link("sweep", { filters: { hz: value, hidden: "show", snapshot: p.snapshot } }));
    } catch (error) { problem.textContent = error.message; }
  } } }, input, h("button", { class: "btn" }, "Look up"),
    p.hz && anchor(`Search ${mhz(Number(p.hz))}`, search(p.hz), { cls: "small" }),
    p.hz && anchor("Tune live", link("live", { filters: { hz: p.hz } }), { cls: "small" }),
    button("Detectors", () => detectors(ctx.signal)), problem);
}

async function render(view, ctx) {
  const p = Object.fromEntries(Object.entries(ctx.filters).map(([k, v]) => [k, v[0]]));
  const tab = ctx.tab || "signals";
  const body = h("div", { class: "sweep" }, message("loading"));
  view.append(...ctx.head("Compare the sweep with individual events in the search copy.", lookup(p, ctx)), body);
  const url = (changes = {}, show = tab) => link("sweep", { tab: show, filters: { ...p, offset: undefined, ...changes } });
  const next = (offset) => { ctx.go(url({ offset })); };
  try {
    const [{ snapshot: s, cells }, saved] = await Promise.all([
      get("/sweep", { snapshot: p.snapshot }, ctx.signal),
      get("/sweep/snapshots", { offset: p.snapshot_offset }, ctx.signal),
    ]);
    if (ctx.signal.aborted) return;
    body.replaceChildren();
    if (!s) {
      body.append(note("No sweep has been imported. Look up a frequency above or open ", h("a", { href: link("search") }, "Search"), " for individual events."));
      if (p.hz) body.append(events(Number(p.hz), ctx.signal, p.type));
      return;
    }
    const root = `/sweep/${s.id}`;
    p.snapshot = s.id;
    p.a ||= s.radios[0];
    p.b ||= s.radios.find((r) => r !== p.a);
    p.order ||= "-last";
    const list = h("div", {}, message("loading"));
    const panels = [["signals", "Signals"], ["growth", "New finds"], ["compare", "Radio comparison"], ["plan", "Plan"], ["slices", "Slices"], ["outcomes", "Detector outcomes"], ["quiet", "Quiet channels"], ["sources", "Source recordings"]];
    const switcher = snapshotControls(s, saved, p, url, ctx);
    if (switcher || tab === "diff") panels.push(["diff", "Snapshot changes"]);
    const sensitive = [s.sensitive != null && `${count(s.sensitive)} sensitive`,
      s.additional != null && `${count(s.additional)} new`].filter(Boolean).join(" · ");
    if (switcher) body.append(switcher);
    body.append(tabs("Sweep views", panels.map(([name, title]) => [title, url({ recording: undefined, peak: undefined,
      table_order: name === tab ? p.table_order : undefined }, name), tab === name])),
      h("div", { class: "acts sweep-info" },
        badge(`${label(s.main)} main`), sensitive && badge(sensitive),
        h("span", { class: "small quiet grow" }, `${label(s.main_visits)} main visits`,
          s.sensitive_visits != null && ` · ${count(s.sensitive_visits)} sensitive visits`),
        h("span", { class: "small quiet" }, `Imported ${full(s.imported)}`)));
    const offset = Number(p.offset || 0);
    const paging = { offset, a: p.a, b: p.b };
    keepSortFocus(list, ctx.go);
    if (panels.some(([name]) => name === tab && name !== "signals")) {
      body.append(list);
      let panel, pager;
      const sort = p.table_order;
      if (tab === "outcomes") panel = await detectorHistory(root, p, url, ctx, table, pages, outcomes);
      else if (tab === "diff") panel = await snapshotChanges(s, saved, p, url, ctx, table, pages);
      else if (tab === "sources") panel = await sources(s.id, p, ctx, table, pages, (key) => detail(key, root, ctx.signal), url);
      else {
        const data = await get(`${root}/${tab}`, { ...paging, sort, receiver: tab === "slices" ? p.receiver : undefined }, ctx.signal);
        panel = tab === "growth" ? curve(data.growth) : tab === "compare" ? compare(data.comparison, s.radios, p, url) :
          tab === "plan" ? plan(data.plan, p, url) : tab === "slices" ? slices(data, s.radios, p, url) : quiet(data.quiet, p, url);
        pager = pages(offset, data.next, next);
      }
      if (!ctx.signal.aborted) redraw(() => list.replaceChildren(...[panel, pager].flat().filter(Boolean)));
      return;
    }
    // The chart offers every band up to the last saved cell, even where the trace is missing.
    const cell = p.cell == null ? undefined : Number(p.cell);
    if (cell != null && (!Number.isInteger(cell) || cell < 0 || cell > (cells.at(-1)?.cell ?? -1))) {
      throw new Error("This band was not saved in the sweep.");
    }
    const low = cell == null ? undefined : s.low_hz + cell * s.cell_hz;
    const range = low == null ? {} : { low, high: low+s.cell_hz };
    body.append(spectrum(s, cells, cell, (cell) => ctx.go(url({ cell, hz: undefined })), ctx.signal),
      filters(p, s.radios, url),
      h("div", { class: "acts" }, h("h2", {}, "Signals found"),
        p.type && anchor(`Clear type · ${p.type}`, url({ type: undefined }), { cls: "btn small" }),
        p.hz && anchor(`Clear ${mhz(Number(p.hz))}`, url({ hz: undefined }), { cls: "btn small" })),
      h("p", { class: "small quiet sweep-info" }, "Choose a frequency for visits and neighbours. Confidence describes the name. A decoder lock alone gives no check result. Levels are peaks in dB above the floor."), list);
    if (p.hz) body.append(events(Number(p.hz), ctx.signal, p.type));
    const { q, kind, confidence, checked, radio, hidden, type } = p;
    const load = (scan) => get(`${root}/signals`, { q, kind, confidence, checked, radio, hidden, type, hz: p.hz,
      ...range, ...paging, scan, sort: p.order }, ctx.signal);
    if (p.scan === "compare") {
      const [main, sensitive] = await Promise.all([load("main"), load("sensitive")]);
      redraw(() => list.replaceChildren(note("Each scan has its own list. Only sensitive rows marked new add to the combined list."),
        h("div", { class: "sweep-dual" }, [main, sensitive].map((data, i) => {
          const title = i ? "Sensitive scan" : "Main scan";
          return h("section", {}, h("h3", {}, title), signals(data.signals, root, ctx, p, url, s.radios, title));
        })), pages(offset, main.next ?? sensitive.next, next)));
    } else {
      const data = await load(p.scan);
      redraw(() => list.replaceChildren(...[signals(data.signals, root, ctx, p, url, s.radios)].flat(), pages(offset, data.next, next)));
    }
  } catch (error) {
    if (!ctx.signal.aborted) body.replaceChildren(message("error", { text: error.message, actions: [anchor("Clear filters", link("sweep"))] }));
  }
}

export default { title: "Sweep history", styles: true, render };
