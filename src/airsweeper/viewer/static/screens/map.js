import { positionFilters } from "../actions/map.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { line } from "../core/chart.js";
import { collectionLink } from "../core/collections.js";
import { inform } from "../core/dialog.js";
import { h, svg } from "../core/dom.js";
import { keepSortFocus, redraw } from "../core/focus.js";
import { count } from "../core/format.js";
import { schemeName } from "../core/names.js";
import { anchor, button, field, tabs } from "../core/parts.js";
import { describe, question } from "../core/results.js";
import { openItem, rememberFilters } from "../core/router.js";
import { MAP_KEYS, singleKeysEnabled } from "../core/shortcuts.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";
import { mapColours } from "./map/colours.js";
import { drawArea } from "./map/draw.js";
import { areaFilters, filterBar, stationList } from "./map/filters.js";
import { downloads, overlays } from "./map/layers.js";
import { reportList } from "./map/list.js";
import { playback, replayTime, segments } from "./map/playback.js";
import { background } from "./map/tiles.js";

const SIZE = 200;
const COLLECTION_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const item = ({ key, recording: rec }) => ({ key, rec });
const addressOf = (p) => `${p.recording}:${p.key}`;
const stationName = (who) => who ? `${who.name ? `${who.name} (${who.value})` : who.value} on ${schemeName(who.scheme)}` : "Unknown sender";
const senderLink = (who, { from, to }) =>
  anchor(stationName(who), link("identity", { filters: { id: who.id, from, to } }), { cls: "" });
const hue = (i) => (i * 137.508 + 220) % 360;
const ink = (groups, who) => who ? { "--station-hue": hue(groups.get(who.id).colour) } : {};
const number = (n, unit) => n == null ? "unknown" : `${n} ${unit}`;
const LRRP_MOTION = [["vertical_speed_ms", "Vertical speed", "m/s"], ["altitude_accuracy_m", "Height accuracy", "m"]];

const motion = (p) => [
  `Height ${number(p.altitude_m, "m")}`, `Speed ${number(p.speed_kmh, "km/h")}`,
  `Course ${number(p.course_deg, "°")}`, `SNR ${number(p.snr_db, "dB")}`,
  p.accuracy_m && `Accuracy ${p.accuracy_m} m`, p.cell_minutes && `Grid ${p.cell_minutes}′`,
  ...LRRP_MOTION.map(([key, label, unit]) => Number.isFinite(p[key]) && `${label} ${number(p[key], unit)}`),
].filter(Boolean).join(" · ");

/** Web Mercator in fractions of a world. Put the longitude seam in the largest empty interval. */
function plot(points) {
  const longitude = (p) => (p.longitude + 180) / 360;
  const xs = points.map(longitude).sort((a, b) => a - b);
  let start = xs[0], largest = 1 + xs[0] - xs.at(-1);
  for (let i = 1; i < xs.length; i++) {
    if (xs[i] - xs[i - 1] > largest) {
      largest = xs[i] - xs[i - 1];
      start = xs[i];
    }
  }
  const at = new Map();
  for (const p of points) {
    const x = longitude(p);
    const y = mercatorY(p.latitude);
    at.set(addressOf(p), [x < start ? x + 1 : x, y]);
  }
  return at;
}

function mercatorY(latitude) {
  return (1 - Math.asinh(Math.tan(latitude * Math.PI / 180)) / Math.PI) / 2;
}

function nearby(points) {
  function choose(p) {
    // Let the dialog return focus to the marker before opening Details.
    box.addEventListener("close", () => openItem(item(p)), { once: true });
    box.close();
  }
  const reports = points.map((p) => h("li", {}, h("button", {
    class: "btn", type: "button", on: { click: () => choose(p) },
  }, h("strong", {}, full(p.t)), h("span", {}, stationName(p.station), " · ", p.report),
  h("small", { class: "quiet" }, p.latitude.toFixed(6), ", ", p.longitude.toFixed(6)), h("small", {}, motion(p)))));
  const box = inform(`${points.length} nearby reports`, h("ol", { class: "map-reports" }, reports));
}

function pin(p, groups) {
  const name = stationName(p.station), when = full(p.t);
  const label = groups.get(p.station?.id)?.points[0] === p
    ? h("span", { "aria-hidden": "true" }, p.station.name || p.station.value) : null;
  const node = h("button", {
    type: "button", hidden: true, class: `map-dot ${p.station ? "" : "unattributed"}`,
    style: ink(groups, p.station),
    on: { click: () => marker.members.length > 1 ? nearby(marker.members) : openItem(item(p)) },
  });
  const marker = { p, node, members: [], update };
  function update() {
    const n = marker.members.length;
    if (marker.size === n) return;
    marker.size = n;
    node.classList.toggle("cluster", n > 1);
    const title = `Show ${n} nearby reports`;
    node.setAttribute("aria-label", n > 1 ? title : `Open point: ${name}, ${when}`);
    node.dataset.tip = n > 1 ? title : `${name}\n${when}\n${motion(p)}`;
    if (n > 1) node.setAttribute("aria-haspopup", "dialog");
    else node.removeAttribute("aria-haspopup");
    node.replaceChildren(n > 1 ? String(n) : label || "");
    if (n === 1 && Number.isFinite(p.course_deg)) node.append(h("i", { class: "map-bearing",
      "aria-hidden": "true", style: { transform: `rotate(${p.course_deg}deg)` } }));
  }
  return marker;
}

function grid(points, groups, selected, ctx, isolate, applyArea, signal) {
  let cutoff, trails = true;
  const at = plot(points);
  const ys = [...at.values()].map(([, y]) => y), xs = [...at.values()].map(([x]) => x);
  const west = Math.min(...xs), east = Math.max(...xs), north = Math.min(...ys), south = Math.max(...ys);
  const markers = points.map((p) => pin(p, groups));
  const visible = [];
  const halo = svg("path");
  const routes = svg("svg", { "aria-hidden": "true" });
  const layer = h("div", { class: "map-layer" }, routes, markers.map((m) => m.node));
  const canvas = h("canvas", { "aria-hidden": "true" });
  const credit = h("small", { class: "map-credit", hidden: true }, "© OpenStreetMap contributors · ODbL · openstreetmap.org/copyright");
  const map = h("div", { class: "map-grid", tabindex: "0", role: "region", "aria-label": "Position grid. Arrow keys pan, plus and minus zoom." },
    canvas, layer, h("span", { class: "map-north", "aria-hidden": "true" }, "↑ N"), credit);

  // Keep the centre in world units. All layers use the same undistorted scale in pixels.
  let x, y, world, drag, current, frame, fitted = true;
  const redraw = () => { if (!signal.aborted) frame ??= requestAnimationFrame(draw); };
  signal.addEventListener("abort", () => cancelAnimationFrame(frame), { once: true });
  const status = h("small", { class: "quiet", role: "status" }, "Loading local map…");
  const tiles = background(canvas, credit, status, redraw, signal);
  const overlay = overlays(redraw);
  const drawing = applyArea ? drawArea(map, { apply: applyArea, signal }) : undefined;
  const colours = mapColours(points, (who) => ink(groups, who), redraw);
  layer.prepend(overlay.layer);
  if (drawing) layer.append(drawing.layer);
  for (const marker of markers) {
    for (const name of ["pointerenter", "focus"]) marker.node.addEventListener(name, () => overlay.hover(marker));
    for (const name of ["pointerleave", "blur"]) marker.node.addEventListener(name, () => overlay.hover(null));
  }
  function draw() {
    frame = undefined;
    const width = map.clientWidth, height = map.clientHeight;
    if (!width || !height) return;
    if (fitted) {
      x = (west + east) / 2;
      y = (north + south) / 2;
      world = Math.min(0.78 * width / (east - west), 0.78 * height / (south - north),
        west === east && north === south ? 2 ** 23 : 2 ** 29);
    }
    const left = width / 2 - world * x, top = height / 2 - world * y;
    drawing?.camera(left, top, world);
    const screen = ([u, v]) => [left + world * u, top + world * v];
    // Anchor a group at a real report, so a chain of neighbours cannot move it away.
    visible.length = 0;
    const focused = document.activeElement;
    for (const marker of markers) {
      const { p, node } = marker;
      const [px, py] = screen(at.get(addressOf(p)));
      const outside = p.t > cutoff || px < 0 || px > width || py < 0 || py > height;
      const near = !outside && visible.find((m) => Math.hypot(px - m.px, py - m.py) < 34);
      node.hidden = outside || !!near;
      if (near) near.members.push(p);
      if (node.hidden) {
        node.classList.remove("current");
        node.removeAttribute("aria-current");
        if (node === focused) (near ? near.node : map).focus({ preventScroll: true });
        continue;
      }
      marker.px = px;
      marker.py = py;
      marker.members = [p];
      visible.push(marker);
      node.style.left = `${100 * px / width}%`;
      node.style.top = `${100 * py / height}%`;
    }
    colours.update(colours.station() ? [] : visible.flatMap((marker) => marker.members), cutoff);
    for (const marker of visible) {
      marker.update();
      marker.node.classList.toggle("unattributed", colours.station() && !marker.p.station);
      marker.node.style.removeProperty("--station-colour");
      marker.node.style.removeProperty("--station-hue");
      for (const [key, value] of Object.entries(colours.paint(marker.p))) marker.node.style.setProperty(key, value);
      const chosen = marker.members.includes(current);
      marker.node.classList.toggle("current", chosen);
      if (chosen) marker.node.setAttribute("aria-current", "true");
      else marker.node.removeAttribute("aria-current");
    }
    let outline = "";
    const position = (p) => screen(at.get(addressOf(p)));
    overlay.draw(active, position, ([lon, lat]) => {
      const u = (lon + 180) / 360;
      return screen([u + Math.round((west + east) / 2 - u), mercatorY(lat)]);
    }, world);
    const lines = trails ? segments(active, addressOf, selected, position) : [];
    routes.replaceChildren(halo, ...lines.map(({ from: [x1, y1], to: [x2, y2], point }) => {
      outline += `M${x1} ${y1}L${x2} ${y2}`;
      return svg("line", { x1, y1, x2, y2, style: colours.paint(point) });
    }));
    halo.setAttribute("d", outline);
    tiles(left, top, world, width, height);
  }
  const observer = new ResizeObserver(draw);
  observer.observe(map);
  signal.addEventListener("abort", () => observer.disconnect(), { once: true });
  const move = (dx, dy, factor = 1, px = 0, py = 0) => {
    if (!world || drawing?.active()) return;
    fitted = false;
    const next = Math.max(256, Math.min(2 ** 29, world * factor));
    x += px * (1 / world - 1 / next) - dx / world;
    y += py * (1 / world - 1 / next) - dy / world;
    world = next;
    redraw();
  };
  const reset = () => { if (!drawing?.active()) { fitted = true; redraw(); } };
  function zoom(factor) {
    const cx = map.clientWidth / 2, cy = map.clientHeight / 2;
    const distance = (m) => Math.hypot(m.px - cx, m.py - cy);
    const target = visible.find((m) => m.node === document.activeElement)
      || visible.find((m) => m.members.includes(current))
      || visible.reduce((best, m) => !best || distance(m) < distance(best) ? m : best, null);
    if (!target) return move(0, 0, factor);
    const [u, v] = at.get(addressOf(target.p));
    move(0, 0, factor, (u - x) * world, (v - y) * world);
  }
  map.addEventListener("wheel", (e) => {
    e.preventDefault();
    const box = map.getBoundingClientRect();
    const delta = e.deltaY * [1, 16, box.height][e.deltaMode];
    move(0, 0, 2 ** (-Math.max(-300, Math.min(300, delta)) / 300),
      e.clientX - box.left - box.width / 2, e.clientY - box.top - box.height / 2);
  }, { passive: false });
  const arrows = { ArrowLeft: [35, 0], ArrowRight: [-35, 0], ArrowUp: [0, 35], ArrowDown: [0, -35] };
  map.addEventListener("keydown", (e) => {
    if (Object.hasOwn(arrows, e.key)) move(...arrows[e.key]);
    else if (e.key === "+" || e.key === "=") zoom(1.5);
    else if (e.key === "-") zoom(1 / 1.5);
    else return;
    e.preventDefault();
  });
  map.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest("button")) return;
    drag = e;
    map.setPointerCapture(e.pointerId);
  });
  map.addEventListener("pointermove", (e) => {
    if (drag?.pointerId !== e.pointerId) return;
    move(e.clientX - drag.clientX, e.clientY - drag.clientY);
    drag = e;
  });
  map.addEventListener("lostpointercapture", () => { drag = undefined; });
  let active, onSeek;
  const files = downloads(signal);
  const replay = playback(points, ctx, signal, (time) => {
    cutoff = time;
    active = points.filter((p) => p.t <= cutoff);
    files.update(active);
    onSeek?.(active);
    redraw();
  });
  const tracks = button(`Tracks (${MAP_KEYS.tracks.toUpperCase()})`, () => {
    trails = !trails;
    tracks.setAttribute("aria-pressed", trails);
    redraw();
  }, { cls: "small", pressed: true });
  const labels = button(`Labels (${MAP_KEYS.labels.toUpperCase()})`, () => {
    labels.setAttribute("aria-pressed", !layer.classList.toggle("hide-labels"));
  }, { cls: "small", pressed: true });
  function shortcut(e) {
    if (!map.isConnected || drawing?.active() || ctx.item || !singleKeysEnabled() || e.isComposing || e.defaultPrevented ||
        e.ctrlKey || e.metaKey || e.altKey || e.repeat ||
        e.target.closest("input,select,textarea,[contenteditable],dialog,aside[aria-label='Details']")) return;
    const key = e.key.toLowerCase();
    if (key === MAP_KEYS.tracks) tracks.click();
    else if (key === MAP_KEYS.labels) labels.click();
    else if (key === MAP_KEYS.fit) reset();
    else if (key === MAP_KEYS.isolate) {
      const target = visible.find((m) => m.node === e.target || m.node.matches(":hover")) || visible.find((m) => m.p.station);
      if (selected || target?.p.station) isolate(selected ? "" : target.p.station.id);
    } else return;
    e.preventDefault();
  }
  // T normally tags the open item. Reserve it only on a map without Details.
  document.addEventListener("keydown", (e) => {
    if (e.key.toLowerCase() === MAP_KEYS.tracks) shortcut(e);
  }, { capture: true, signal });
  document.addEventListener("keydown", shortcut, { signal });
  const zoomers = h("div", { class: "map-zoom", role: "group", "aria-label": "Map view" },
    button("+", () => zoom(1.5), { cls: "small", aria: "Zoom in" }),
    button("−", () => zoom(1 / 1.5), { cls: "small", aria: "Zoom out" }),
    button("Fit points", reset, { cls: "small" }), tracks, labels, status);
  replay.controls.append(colours.control);
  const extras = [drawing?.controls, colours.legend, overlay.controls, files.controls];
  return { zoomers, map, replay, extras,
    observe(run) { onSeek = run; run(active); },
    show(p) {
      current = p;
      if (p && !fitted && !visible.some((m) => m.members.includes(p))) [x, y] = at.get(addressOf(p));
      redraw();
    },
  };
}

function mapView(points, groups, selected, ctx, { isolate, sync, applyArea, sender, signal }) {
  const { map, zoomers, show, replay, extras, observe } = grid(points, groups, selected, ctx, isolate, applyArea, signal);
  const stations = stationList(groups, { selected, name: stationName,
    link: sender, ink: (who) => ink(groups, who) });
  function update(active) {
    sync(active);
    stations.update(active);
  }
  const side = h("aside", { class: "card map-stations", "aria-label": "Stations on this page" },
    h("h2", {}, "Stations"), stations.controls, stations.legend, stations.empty);
  if (!selected) observe(update);
  else {
    const ordered = [...points].reverse(); // the API presents newest first
    let index = 0;
    const readout = h("p", { class: "small", role: "status" });
    const previous = button("Previous point", () => step(-1), { cls: "small" });
    const next = button("Next point", () => step(1), { cls: "small" });
    const open = button("Open packet", () => openItem(item(ordered[index])), { cls: "small" });
    let available;
    function step(by) {
      index += by;
      const p = ordered[index];
      if (index >= available) return replay.jump(p.t);
      show(p);
      readout.textContent = p ? `Point ${index + 1} of ${ordered.length}: ${full(p.t)}` : "No reports yet at this time.";
      open.disabled = !p;
      previous.disabled = index <= 0;
      next.disabled = index === ordered.length - 1;
    }
    const charts = h("div");
    side.append(h("div", { class: "map-step" }, readout, h("div", { class: "acts" }, previous, next, open)), charts);
    observe((active) => {
      update(active);
      available = active.length;
      index = Math.min(Math.max(0, index), available - 1);
      step(0);
      charts.replaceChildren();
      for (const [key, label, unit] of [["altitude_m", "Height", "m"], ["snr_db", "SNR", "dB"]]) {
        const samples = ordered.slice(0, available).flatMap((p, i) => Number.isFinite(p[key]) ? [{
          x: Date.parse(p.t), y: p[key], breakBefore: !p.previous || !Number.isFinite(ordered[i - 1]?.[key]),
          open: () => step(i - index),
        }] : []);
        if (samples.length) charts.append(h("h3", {}, label), line({ label, points: samples, small: true,
          showX: (t) => full(new Date(t).toISOString()), showY: (v) => number(v, unit), y: label }));
      }
    });
  }
  return h("div", { class: "map-layout" }, h("div", {}, map, zoomers, replay.controls, extras), side);
}

function render(view, ctx) {
  const { collection, after, station: _station, replay: _replay, ...search } = ctx.filters;
  const scoped = Boolean(collection);
  const collectionId = collection?.length === 1 && COLLECTION_ID.test(collection[0]) ? collection[0] : undefined;
  const scope = { collection, view: ctx.filters.view };
  const filters = scoped ? scope : positionFilters(search);
  const tab = ctx.tab === "list" ? "list" : undefined;
  const apply = (next) => ctx.go(link("map", { tab, sort: ctx.sort, filters: next }));
  const bar = !scoped && filterBar(filters, apply);
  const viewLink = (tab, changes = {}, sort = ctx.sort) => link("map", { tab, sort, filters: {
    ...filters, ...(!scoped && { after, station: ctx.filters.station }), replay: ctx.filters.replay, ...changes,
  } });
  const sender = scoped ? stationName : (who) => senderLink(who, filters);
  const labels = scoped ? [] : Object.entries(filters).flatMap(([name, values]) =>
    values.map((v) => h("span", { class: "tag" }, name === "q" ? v : describe(name, v))));
  const content = h("div");
  if (tab) keepSortFocus(content, ctx.go);
  const listLink = () => viewLink("list", {}, ctx.sort || "-t");
  const navigation = tabs("Position view", [["Map", viewLink(undefined), !tab], ["List", listLink(), !!tab]]);
  const side = !scoped ? anchor("Open in Search", link("search", { filters })) : collectionId
    ? anchor("Back to collection", collectionLink(collectionId, scope.view?.[0]))
    : anchor("All collections", link("collections"));
  const sub = scoped ? "Checked location reports from this collection only, not proof of who sent them."
    : "Checked location reports, not proof of who sent them.";
  view.append(...ctx.head(sub, side), navigation);
  if (bar) view.append(h("div", { class: "map-filters", "aria-label": "Search filters" }, labels), bar.controls);
  view.append(content);

  let drawing, localStation = "";
  function draw(reply) {
    drawing?.abort();
    drawing = new AbortController();
    const signal = AbortSignal.any([ctx.signal, drawing.signal]);
    const selected = scoped ? localStation : ctx.filters.station?.[0] || "";
    const groups = new Map();
    for (const p of reply.points) {
      if (!p.station) continue;
      if (!groups.has(p.station.id)) groups.set(p.station.id, { who: p.station, points: [] });
      groups.get(p.station.id).points.push(p);
    }
    const ordered = [...groups.values()].sort((a, b) => a.who.id.localeCompare(b.who.id));
    ordered.forEach((group, colour) => { group.colour = colour; });
    const reports = selected ? groups.get(selected)?.points || [] : reply.points;
    const limit = tab && replayTime(ctx);
    const points = limit ? reports.filter((p) => p.t <= limit) : reports;
    const gaps = points.filter((p) => p.gap).length;
    const where = reply.searched_back_to && full(reply.searched_back_to);
    const pages = !scoped && h("div", { class: "acts map-pages" },
      after && anchor("Newest positions", viewLink(tab, { after: undefined, station: undefined })),
      !reply.complete && anchor("Earlier positions", viewLink(tab, { after: reply.after, station: undefined })),
      where && h("span", { class: "small quiet" }, `Read back to ${where}. More matches may follow.`));
    const empty = message(reply.empty === "indexing" ? "indexing" : "empty", {
      title: selected ? "This station has no points on this page" : scoped ? "No checked positions in this collection view" : "No positions on this page",
      text: scoped ? "Only available, checked reports saved in this collection view are shown."
        : "Look at earlier positions or change the filters above.",
    });
    const applyArea = !scoped && ((term) => apply(areaFilters(filters, reply.read || [], term)));
    // Station is a projection of this page, like replay, not part of the positions query.
    function isolate(station, picking = false) {
      if (ctx.item) openItem(undefined);
      if (scoped) localStation = station;
      else rememberFilters(ctx, { ...ctx.filters, station: station || undefined });
      draw(reply);
      content.querySelector(picking ? "select[name=station]" : ".map-grid").focus({ preventScroll: true });
    }
    const picker = field("Station on this page", {
      name: "station", value: selected, options: [["", "All stations and unknown senders"], ...ordered.map(({ who }) => [who.id, stationName(who)]),
        ...(selected && !groups.has(selected) ? [[selected, "Station not on this page"]] : [])],
      on: { change: (e) => isolate(e.target.value, true) },
    });
    const info = tab ? null : h("p", { class: "quiet small map-info" },
      "Drag to pan. Scroll to zoom at the pointer. Unknown senders never join a trail. ",
      `Trails stop at gaps over ${reply.gap_seconds / 3600} hours${scoped ? "." : " and at batch boundaries."}`,
      gaps ? ` ${count(gaps)} ${gaps === 1 ? "gap" : "gaps"} in these reports.` : "");
    const total = h("p", { class: "quiet small", role: "status" });
    function sync(active) {
      navigation.firstElementChild.href = viewLink(undefined);
      navigation.lastElementChild.href = listLink();
      total.textContent = `${count(active.length)} ${active.length === 1 ? "position" : "positions"} ${scoped ? "in this collection view" : "on this page"}`;
    }
    sync(points);
    const shown = !points.length ? empty : tab
      ? reportList(points, { sort: ctx.sort, signal }, { stationName, senderLink: sender, motion: LRRP_MOTION })
      : mapView(points, groups, selected, ctx, { isolate, sync, applyArea, sender, signal });
    content.replaceChildren(...(scoped ? [h("h2", {}, reply.name)] : []),
      h("div", { class: "map-controls" }, picker, total),
      ...(reply.notes || []).map((note) => h("p", { class: "quiet small" }, note)), info || "", shown,
      ...(pages ? [pages] : []));
  }

  async function load() {
    content.replaceChildren(message("loading", { title: "Loading positions" }));
    try {
      if (scoped) {
        if (!collectionId) {
          content.replaceChildren(message("error", { text: "Choose one collection." }));
          return;
        }
        const reply = await get(`/collections/${collectionId}/positions`, { view: scope.view }, ctx.signal);
        if (!ctx.signal.aborted) redraw(() => draw(reply));
        return;
      }
      let reply, from = after?.[0];
      const points = [];
      // Bound the overview even when a sparse read finds nothing before its time limit.
      for (let reads = 0; reads < 5; reads++) {
        reply = await get("/positions", { ...question(filters), after: from, limit: SIZE }, ctx.signal);
        points.push(...reply.points);
        if (reply.complete || points.length >= 5 * SIZE) break;
        from = reply.after;
      }
      if (!ctx.signal.aborted) redraw(() => {
        bar.read(reply.read);
        draw({ ...reply, points });
      });
    } catch (error) {
      if (ctx.signal.aborted) return;
      if (error.retry === undefined) console.error(error);
      content.replaceChildren(message("error", { text: error.retry !== undefined ? error.message : undefined,
        actions: error.retry ? [button("Try again", load, { cls: "main" })] : !scoped && after ? [anchor("Newest positions", viewLink(tab, { after: undefined }))] : [] }));
    }
  }
  load();
}

export default { title: "Map", styles: true, render,
  resume(_, ctx) { if (ctx.filters.collection) ctx.reload(); },
};
