import { h, svg } from "../../core/dom.js";
import { button, check, field } from "../../core/parts.js";

const total = (n, unit) => `${n} ${unit}${n === 1 ? "" : "s"}`;
const OVERLAY_KEY = "airsweeper-map-overlay-v1";
const OVERLAY_LIMIT = 2 ** 20;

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

function storedGeometry({ receivers, paths }) {
  const features = [
    ...paths.map((coordinates) => ({ type: "LineString", coordinates })),
    ...[...receivers].map(([receiver, coordinates]) => ({ type: "Feature",
      properties: { receiver }, geometry: { type: "Point", coordinates } })),
  ];
  return JSON.stringify({ type: "FeatureCollection", features });
}

/** Keep optional receiver positions local. Save only recognised geometry, and only by request. */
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
  const outline = horizon.querySelector("input");
  const remember = check("Remember overlay in this browser", { disabled: true,
    on: { change: () => {
      if (saved.checked) persist();
      else removeSaved();
    } } });
  const saved = remember.querySelector("input");
  const clear = button("Clear overlay", () => {
    revision++;
    input.value = "";
    geometry = undefined;
    outline.checked = false;
    setControls();
    removeSaved();
    redraw();
  }, { cls: "small", disabled: true });
  function describe(location) {
    return geometry ? `${total(geometry.paths.length, "outline")}, ${total(geometry.receivers.size, "receiver")}. ${location}` : location;
  }
  function setControls() {
    saved.disabled = !geometry;
    clear.disabled = !geometry;
  }
  function removeSaved() {
    try {
      localStorage.removeItem(OVERLAY_KEY);
      saved.checked = false;
      status.textContent = describe(geometry ? "Local to this view." : "Overlay cleared.");
    } catch {
      // Do not report a successful removal if the browser refused it.
      if (geometry) saved.checked = true;
      clear.disabled = false;
      status.textContent = "Cannot clear this browser’s storage. Clear the viewer’s site data to remove saved overlays.";
    }
  }
  function persist() {
    try {
      const text = storedGeometry(geometry);
      if (new TextEncoder().encode(text).length > OVERLAY_LIMIT) throw new Error("Large overlay");
      localStorage.setItem(OVERLAY_KEY, text);
      status.textContent = describe("Saved in this browser.");
    } catch {
      removeSaved();
      if (!saved.checked) status.textContent = describe("Cannot save in this browser. Local to this view.");
    }
  }
  const upload = field("Local horizon or receivers (GeoJSON)", { name: "terrain", type: "file", accept: ".geojson,.json",
    on: { change: async (e) => {
      const file = e.target.files[0], id = ++revision;
      if (!file) return;
      clear.disabled = false; // A pending read can also be cancelled.
      try {
        if (file.size > OVERLAY_LIMIT) throw new Error("Large file");
        const result = localGeometry(JSON.parse(await file.text()));
        if (id !== revision) return;
        geometry = result;
        outline.checked = !!geometry.paths.length;
        if (saved.checked) persist();
        else status.textContent = describe("Local to this view.");
        setControls();
        redraw();
      } catch {
        if (id === revision) {
          input.value = "";
          setControls();
          status.textContent = "Choose GeoJSON lines, polygons or named receiver points up to 1 MiB.";
        }
      }
    } } });
  const input = upload.querySelector("input");
  try {
    const text = localStorage.getItem(OVERLAY_KEY);
    if (text) {
      if (text.length > OVERLAY_LIMIT) throw new Error("Large overlay");
      geometry = localGeometry(JSON.parse(text));
      outline.checked = !!geometry.paths.length;
      saved.checked = true;
      setControls();
      status.textContent = describe("Saved in this browser.");
    }
  } catch {
    // Invalid or inaccessible storage must not break the map or prevent clearing it.
    clear.disabled = false;
    status.textContent = "Cannot load the saved overlay in this browser.";
  }
  const controls = h("details", { class: "map-options" }, h("summary", {}, "Reception and terrain"),
    h("div", { class: "map-controls" }, heat, horizon, hops, mask, upload, remember, clear, status));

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

const CSV_COLUMNS = ["t", "report", "latitude", "longitude", "altitude_m", "speed_kmh", "course_deg",
  "vertical_speed_ms", "altitude_accuracy_m", "freq_hz", "snr_db", "receiver"];

/** CSV of report measurements and receiver, without station identities or uploaded overlays. */
export function positionsCsv(points) {
  function cell(value) {
    if (value == null) return "";
    if (typeof value === "number") return String(value);
    // Quoting alone does not stop a spreadsheet interpreting text as a formula.
    const text = String(value);
    const safe = /^[\t\r\n]/u.test(text) || /^[=+\-@'|%＝＋－＠]/u.test(text.trimStart()) ? `'${text}` : text;
    return `"${safe.replaceAll('"', '""')}"`;
  }
  return [CSV_COLUMNS, ...points.map((p) => CSV_COLUMNS.map((name) => cell(p[name])))].map((row) => row.join(",")).join("\r\n") + "\r\n";
}

/** Download the reports on this page, respecting isolation, replay and any row selection. */
export function downloads(signal, { formats = ["GeoJSON", "KML", "GPX"], label = "Download reports:" } = {}) {
  let shown = [];
  const status = h("small", { role: "status" });
  async function save(kind) {
    if (!shown.length) return;
    const items = shown.map(({ key, recording }) => ({ key, recording }));
    status.textContent = "Preparing positions…";
    try {
      let blob;
      if (kind === "csv") blob = new Blob([positionsCsv(shown)], { type: "text/csv;charset=utf-8" });
      else {
        // The API rechecks the references and exports only report geometry and public measurements.
        const response = await fetch(`/api/v1/positions.${kind}`, { method: "POST", signal,
          mode: "same-origin", redirect: "error", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ items }) });
        if (!response.ok) throw new Error("Export failed");
        blob = await response.blob();
      }
      if (signal.aborted) return;
      const href = URL.createObjectURL(blob);
      h("a", { href, download: `positions.${kind}` }).click();
      setTimeout(() => URL.revokeObjectURL(href), 1000);
      status.textContent = `${total(items.length, "report")} exported.`;
    } catch {
      if (!signal.aborted) status.textContent = "Cannot export these reports. Reload the map and try again.";
    }
  }
  const buttons = formats.map((kind) => button(kind, () => save(kind.toLowerCase()), { cls: "small" }));
  return { controls: h("div", { class: "map-controls" }, label, buttons, status),
    update(points) {
      shown = points;
      for (const control of buttons) control.disabled = !points.length;
      status.textContent = "";
    } };
}
