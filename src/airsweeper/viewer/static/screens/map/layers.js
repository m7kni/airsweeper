import { h, svg } from "../../core/dom.js";
import { button, check, field } from "../../core/parts.js";

const total = (n, unit) => `${n} ${unit}${n === 1 ? "" : "s"}`;

function coordinate(pair) {
  if (!Array.isArray(pair) || !Number.isFinite(pair[0]) || !Number.isFinite(pair[1]) ||
      Math.abs(pair[0]) > 180 || Math.abs(pair[1]) > 90) throw new Error("Invalid coordinate");
  return pair.slice(0, 2);
}

// Import geometry, never HTML, styles, addresses or external references.
function localGeometry(data) {
  const receivers = new Map(), paths = [];
  function line(points) {
    if (!Array.isArray(points) || points.length < 2) throw new Error("Invalid line");
    paths.push(points.map(coordinate));
  }
  function add(geometry, name) {
    const { type, coordinates } = geometry;
    if (type === "Point" && typeof name === "string" && name) receivers.set(name, coordinate(coordinates));
    else if (type === "LineString") line(coordinates);
    else if (type === "Polygon" || type === "MultiLineString") coordinates.forEach(line);
    else if (type === "MultiPolygon") coordinates.forEach((polygon) => polygon.forEach(line));
    else throw new Error("Unsupported geometry");
  }
  for (const f of data.type === "FeatureCollection" ? data.features : [data]) {
    if (f.type === "Feature") add(f.geometry, f.properties?.receiver);
    else add(f);
  }
  if (!paths.length && !receivers.size) throw new Error("Empty file");
  return { receivers, paths };
}

/** Keep optional receiver positions in this view only, never in a request or the address. */
export function overlays(redraw) {
  const layer = svg("svg", { "aria-hidden": "true", class: "map-overlays" });
  const status = h("small", { role: "status" });
  const density = svg("radialGradient", { id: "map-density" },
    svg("stop", { offset: "0%", "stop-color": "#ff6900", "stop-opacity": 0.55 }),
    svg("stop", { offset: "100%", "stop-color": "#ff9700", "stop-opacity": 0 }));
  let geometry, hovered, revision = 0;
  const toggle = (label, name, checked = false) => check(label, { name, checked, on: { change: redraw } });
  const heat = toggle("Reception density", "density");
  const horizon = toggle("Horizon", "horizon");
  const hops = toggle("Receiver links", "hops");
  const mask = toggle("Round receiver to 0.1°", "mask", true);
  const enabled = (node) => node.querySelector("input").checked;
  const upload = field("Local horizon or receivers (GeoJSON)", { name: "terrain", type: "file", accept: ".geojson,.json",
    on: { change: async (e) => {
      const file = e.target.files[0], id = ++revision;
      geometry = undefined;
      status.textContent = "";
      redraw();
      if (!file) return;
      try {
        if (file.size > 2 ** 20) throw new Error("Large file");
        const result = localGeometry(JSON.parse(await file.text()));
        if (id !== revision) return;
        geometry = result;
        status.textContent = `${total(result.paths.length, "outline")}, ${total(result.receivers.size, "receiver")}. Local to this view.`;
        horizon.querySelector("input").checked = !!result.paths.length;
        redraw();
      } catch {
        if (id === revision) status.textContent = "Choose GeoJSON lines, polygons or named receiver points up to 1 MiB.";
      }
    } } });
  const controls = h("details", { class: "map-options" }, h("summary", {}, "Reception and terrain"),
    h("div", { class: "map-controls" }, heat, horizon, hops, mask, upload, status));

  function draw(points, position, project, world) {
    const nodes = [svg("defs", {}, density)];
    const showHeat = enabled(heat);
    for (const p of points) {
      const [x, y] = position(p);
      if (showHeat) nodes.push(svg("circle", { cx: x, cy: y, r: 30, fill: "url(#map-density)" }));
      const cos = Math.max(0.01, Math.cos(p.latitude * Math.PI / 180));
      const width = Math.max(world * p.cell_minutes / 21600, 2 * world * p.accuracy_m / (40075017 * cos));
      const height = Math.max(width, world * p.cell_minutes / (21600 * cos));
      if (width >= 1) nodes.push(svg("rect", { class: "map-error", x: x - width / 2, y: y - height / 2, width, height }));
    }
    if (geometry && enabled(horizon)) {
      for (const path of geometry.paths) nodes.push(svg("polyline", {
        class: "map-horizon", points: path.map((pair) => project(pair).join(",")).join(" "),
      }));
    }
    if (geometry && enabled(hops) && hovered?.members.length === 1 && points.includes(hovered.p)) {
      const p = hovered.p, receiver = geometry.receivers.get(p.receiver);
      if (receiver) {
        const [x, y] = project(enabled(mask) ? receiver.map((v) => Math.round(v * 10) / 10) : receiver);
        const [px, py] = position(p);
        nodes.push(svg("polyline", { class: "map-hop", points: `${px},${py} ${x},${y}` }));
        if (Number.isFinite(p.snr_db)) nodes.push(svg("text", { class: "map-snr",
          x: (px + x) / 2, y: (py + y) / 2, "text-anchor": "middle" }, `${p.snr_db} dB`));
      }
    }
    layer.replaceChildren(...nodes);
  }
  return { layer, controls, draw, hover(marker) { hovered = marker; redraw(); } };
}

/** Send only the item references on this page, respecting isolation and replay. */
export function downloads(signal) {
  let shown = [];
  const status = h("small", { role: "status" });
  async function save(kind) {
    if (!shown.length) return;
    const items = shown.map(({ key, recording }) => ({ key, recording }));
    status.textContent = "Preparing positions…";
    try {
      const response = await fetch(`/api/v1/positions.${kind}`, { method: "POST", signal,
        mode: "same-origin", redirect: "error", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items }) });
      if (!response.ok) throw new Error("Export failed");
      const href = URL.createObjectURL(await response.blob());
      h("a", { href, download: `positions.${kind}` }).click();
      setTimeout(() => URL.revokeObjectURL(href), 1000);
      status.textContent = `${total(items.length, "report")} exported.`;
    } catch {
      if (!signal.aborted) status.textContent = "Cannot export these reports. Reload the map and try again.";
    }
  }
  const buttons = ["GeoJSON", "KML", "GPX"].map((kind) => button(kind, () => save(kind.toLowerCase()), { cls: "small" }));
  return { controls: h("div", { class: "map-controls" }, "Download reports:", buttons, status),
    update(points) {
      shown = points;
      for (const control of buttons) control.disabled = !points.length;
      status.textContent = "";
    } };
}
