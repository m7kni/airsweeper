import { positionFilters } from "../actions/map.js";
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h, svg } from "../core/dom.js";
import { count } from "../core/format.js";
import { anchor, button, field, tabs } from "../core/parts.js";
import { describe, question } from "../core/results.js";
import { openItem } from "../core/router.js";
import { table } from "../core/rows.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";

const SIZE = 200;
const item = ({ key, recording: rec }) => ({ key, rec });
const addressOf = (p) => `${p.recording}:${p.key}`;
const stationName = (who) => who ? `${who.name ? `${who.name} (${who.value})` : who.value} on ${who.scheme}` : "Unknown sender";
const hue = (i) => (i * 137.508 + 220) % 360;
const ink = (groups, who) => who ? { "--station-hue": hue(groups.get(who.id).colour) } : {};
const number = (n, unit) => n === null ? "unknown" : `${n} ${unit}`;

const COLUMNS = [
  ["t", "Time", (p) => full(p.t)],
  ["report", "Report"],
  ["station", "Sender", (p) => p.station ? anchor(stationName(p.station), link("identity", { filters: { id: p.station.id } }), { cls: "" }) : stationName(null)],
  ["latitude", "Latitude", (p) => p.latitude.toFixed(6), true],
  ["longitude", "Longitude", (p) => p.longitude.toFixed(6), true],
  ["altitude_m", "Height", (p) => number(p.altitude_m, "m"), true],
  ["speed_kmh", "Speed", (p) => number(p.speed_kmh, "km/h"), true],
  ["course_deg", "Course", (p) => number(p.course_deg, "°"), true],
];

function list(points, sort = "-t") {
  const field = sort.replace(/^-/, "");
  const desc = sort.startsWith("-") ? -1 : 1;
  const value = (p) => field === "station" ? p.station && stationName(p.station) : p[field];
  const rows = COLUMNS.some(([name]) => name === field) ? points.toSorted((a, b) => {
    const left = value(a), right = value(b);
    if (left === right) return 0;
    if (left === null || right === null) return left === null ? 1 : -1;
    return desc * (typeof left === "string" ? left.localeCompare(right) : left - right);
  }) : points;
  return table({ label: "Position reports", columns: COLUMNS.map(([name, label, cell, num]) => ({
    name, label, cell: cell || ((p) => p[name]), num,
  })), rows, item });
}

/** Fit the points on a north-up grid. Put the longitude seam in the largest empty interval. */
function plot(points) {
  const wrap = (n) => (n + 360) % 360;
  const longitudes = points.map((p) => wrap(p.longitude)).sort((a, b) => a - b);
  let start = longitudes[0], largest = -1;
  longitudes.forEach((lon, i) => {
    const next = longitudes[i + 1] ?? longitudes[0] + 360;
    if (next - lon > largest) {
      largest = next - lon;
      start = wrap(next);
    }
  });
  const low = Math.min(...points.map((p) => p.latitude)), high = Math.max(...points.map((p) => p.latitude));
  const scale = Math.max(0.01, Math.cos((low + high) * Math.PI / 360));
  const width = (360 - largest) * scale;
  const range = Math.max(width / 1.7, high - low, 0.000001); // leave some room when the fixes coincide
  return new Map(points.map((p) => [addressOf(p), [
    50 + 78 * (wrap(wrap(p.longitude) - start) * scale - width / 2) / (1.7 * range),
    50 - 78 * (p.latitude - (high + low) / 2) / range,
  ]]));
}

function grid(points, groups) {
  const at = plot(points);
  const paths = points.filter((p) => p.previous && at.has(addressOf(p.previous))).map((p) => {
    const [x1, y1] = at.get(addressOf(p.previous)), [x2, y2] = at.get(addressOf(p));
    return svg("line", { x1, y1, x2, y2, style: ink(groups, p.station), "vector-effect": "non-scaling-stroke" });
  });
  const markers = new Map();
  for (const p of points) {
    const [x, y] = at.get(addressOf(p));
    const when = full(p.t), name = stationName(p.station);
    const marker = h("button", {
      type: "button", class: `map-dot ${p.station ? "" : "unattributed"}`,
      "aria-label": `Open point: ${name}, ${when}`, "data-tip": `${name}\n${when}`,
      style: { left: `${x}%`, top: `${y}%`, ...ink(groups, p.station) }, on: { click: () => openItem(item(p)) },
    });
    if (groups.get(p.station?.id)?.points[0] === p) marker.append(h("span", { "aria-hidden": "true" }, p.station.name || p.station.value));
    markers.set(p, marker);
  }
  const layer = h("div", { class: "map-layer" },
    svg("svg", { viewBox: "0 0 100 100", preserveAspectRatio: "none", "aria-hidden": "true" }, paths), [...markers.values()]);
  const map = h("div", { class: "map-grid", tabindex: "0", role: "region", "aria-label": "Position grid. Arrow keys pan, plus and minus zoom." },
    layer, h("span", { class: "map-north", "aria-hidden": "true" }, "↑ N"));
  let x = 0, y = 0, zoom = 1, drag, current;
  const move = (dx, dy, factor = 1) => {
    zoom = Math.max(0.5, Math.min(8, zoom * factor));
    x += dx;
    y += dy;
    layer.style.transform = `translate(${x}px, ${y}px) scale(${zoom})`;
    for (const marker of markers.values()) marker.style.setProperty("--inverse", 1 / zoom);
  };
  const reset = () => { x = 0; y = 0; zoom = 1; move(0, 0); };
  const arrows = { ArrowLeft: [35, 0], ArrowRight: [-35, 0], ArrowUp: [0, 35], ArrowDown: [0, -35] };
  map.addEventListener("keydown", (e) => {
    if (e.target !== map) return;
    if (Object.hasOwn(arrows, e.key)) move(...arrows[e.key]);
    else if (e.key === "+" || e.key === "=") move(0, 0, 1.5);
    else if (e.key === "-") move(0, 0, 1 / 1.5);
    else return;
    e.preventDefault();
  });
  map.addEventListener("pointerdown", (e) => {
    if (e.button !== 0 || e.target.closest("button")) return;
    drag = e.pointerId;
    map.setPointerCapture(drag);
  });
  map.addEventListener("pointermove", (e) => { if (drag === e.pointerId) move(e.movementX, e.movementY); });
  map.addEventListener("lostpointercapture", () => { drag = undefined; });
  const zoomers = h("div", { class: "map-zoom", role: "group", "aria-label": "Map view" },
    button("+", () => move(0, 0, 1.5), { cls: "small", aria: "Zoom in" }),
    button("−", () => move(0, 0, 1 / 1.5), { cls: "small", aria: "Zoom out" }),
    button("Fit points", reset, { cls: "small" }));
  return { zoomers, map, show(p) {
    markers.get(current)?.classList.remove("current");
    current = p;
    markers.get(current)?.classList.add("current");
  } };
}

function mapView(points, groups, selected) {
  const { map, zoomers, show } = grid(points, groups);
  const legend = h("ul", { class: "map-legend" },
    [...groups.values()].filter(({ who }) => !selected || selected === who.id).map(({ who, points }) =>
      h("li", { style: ink(groups, who) }, h("i", { "aria-hidden": "true" }),
        anchor(stationName(who), link("identity", { filters: { id: who.id } }), { cls: "" }),
        h("small", { class: "quiet" }, `${count(points.length)} ${points.length === 1 ? "point" : "points"}`))),
    !selected && points.some((p) => !p.station) && h("li", {}, h("i", { class: "unattributed", "aria-hidden": "true" }), "Unknown sender"));
  const side = h("aside", { class: "card map-stations", "aria-label": "Stations on this page" }, h("h2", {}, "Stations"), legend);
  if (selected) {
    const ordered = [...points].reverse(); // the API presents newest first
    let index = 0;
    const readout = h("p", { class: "small", role: "status" });
    const previous = button("Previous point", () => step(-1), { cls: "small" });
    const next = button("Next point", () => step(1), { cls: "small" });
    const open = button("Open packet", () => openItem(item(ordered[index])), { cls: "small" });
    function step(by) {
      index += by;
      const p = ordered[index];
      show(p);
      readout.textContent = `Point ${index + 1} of ${ordered.length}: ${full(p.t)}`;
      previous.disabled = index === 0;
      next.disabled = index === ordered.length - 1;
    }
    step(0);
    side.append(h("div", { class: "map-step" }, readout, h("div", { class: "acts" }, previous, next, open)));
  }
  return h("div", { class: "map-layout" }, h("div", {}, map, zoomers), side);
}

function render(view, ctx) {
  const { after, station, ...search } = ctx.filters;
  const filters = positionFilters(search);
  const selected = station?.[0] || "";
  const tab = ctx.tab === "list" ? "list" : undefined;
  const viewLink = (tab, changes = {}, sort = ctx.sort) => link("map", { tab, sort, filters: { ...filters, after, station, ...changes } });
  const openSearch = anchor("Open in Search", link("search", { filters }));
  const labels = Object.entries(filters).flatMap(([name, values]) => values.map((v) => h("span", { class: "tag" }, name === "q" ? v : describe(name, v))));
  const content = h("div");
  view.append(...ctx.head("Checked location reports, not proof of who sent them.", openSearch),
    tabs("Position view", [["Map", viewLink(undefined), !tab], ["List", viewLink("list", {}, ctx.sort || "-t"), !!tab]]),
    h("div", { class: "map-filters", "aria-label": "Search filters" }, labels), content);

  function draw(reply) {
    const groups = new Map();
    for (const p of reply.points) {
      if (!p.station) continue;
      if (!groups.has(p.station.id)) groups.set(p.station.id, { who: p.station, points: [] });
      groups.get(p.station.id).points.push(p);
    }
    const ordered = [...groups.values()].sort((a, b) => a.who.id.localeCompare(b.who.id));
    ordered.forEach((group, colour) => { group.colour = colour; });
    const points = selected ? groups.get(selected)?.points || [] : reply.points;
    const gaps = points.filter((p) => p.gap).length;
    const where = reply.searched_back_to && full(reply.searched_back_to);
    const pages = h("div", { class: "acts map-pages" },
      after && anchor("Newest positions", viewLink(tab, { after: undefined, station: undefined })),
      !reply.complete && anchor("Earlier positions", viewLink(tab, { after: reply.after, station: undefined })),
      where && h("span", { class: "small quiet" }, `Read back to ${where}. More matches may follow.`));
    const empty = message(reply.empty === "indexing" ? "indexing" : "empty", {
      title: selected ? "This station has no points on this page" : "No positions on this page",
      text: "Look at earlier positions or change the filters in Search.",
    });
    const picker = field("Station on this page", {
      name: "station", value: selected, options: [["", "All stations and unknown senders"], ...ordered.map(({ who }) => [who.id, stationName(who)]),
        ...(selected && !groups.has(selected) ? [[selected, "Station not on this page"]] : [])],
      on: { change: (e) => ctx.go(viewLink(tab, { station: e.target.value }), { replace: true }) },
    });
    const info = tab ? null : h("p", { class: "quiet small map-info" },
      "Grid only; no background map. Unknown senders never join a trail. ",
      `Trails stop at gaps over ${reply.gap_seconds / 3600} hours and at page boundaries.`,
      gaps ? ` ${count(gaps)} ${gaps === 1 ? "gap" : "gaps"} in these reports.` : "");
    content.replaceChildren(h("div", { class: "map-controls" }, picker,
      h("p", { class: "quiet small", role: "status" }, `${count(points.length)} ${points.length === 1 ? "position" : "positions"} on this page`)),
      ...reply.notes.map((note) => h("p", { class: "quiet small" }, note)),
      ...(info ? [info] : []), points.length ? tab ? list(points, ctx.sort) : mapView(points, groups, selected) : empty, pages);
  }

  async function load() {
    content.replaceChildren(message("loading", { title: "Loading positions" }));
    try {
      let reply, from = after?.[0];
      // A first read can run out of time before it finds one. That is not the end, so go on by itself.
      for (let reads = 0; reads < 5; reads++) {
        reply = await get("/positions", { ...question(filters), after: from, limit: SIZE }, ctx.signal);
        if (reply.points.length || reply.complete) break;
        from = reply.after;
      }
      if (!ctx.signal.aborted) draw(reply);
    } catch (error) {
      if (ctx.signal.aborted) return;
      if (error.retry === undefined) console.error(error);
      content.replaceChildren(message("error", { text: error.retry !== undefined ? error.message : undefined,
        actions: error.retry ? [button("Try again", load, { cls: "main" })] : after ? [anchor("Newest positions", viewLink(tab, { after: undefined }))] : [] }));
    }
  }
  load();
}

export default { title: "Map", styles: true, render };
