import { h, svg } from "../../core/dom.js";
import { button } from "../../core/parts.js";

const RAD = Math.PI / 180, EARTH_KM = 6371.0088;
const wrap = (lon) => ((lon + 180) % 360 + 360) % 360 - 180;
const rounded = (n) => String(Number(n.toFixed(6)));

function radius([a, b], [c, d]) {
  const arc = Math.sin((d - b) * RAD / 2) ** 2 + Math.cos(b * RAD) * Math.cos(d * RAD) * Math.sin((c - a) * RAD / 2) ** 2;
  return 2 * EARTH_KM * Math.asin(Math.sqrt(Math.min(1, arc)));
}

/** Make the typed Search term from unwrapped Mercator longitudes, in either drag direction. */
export function areaTerm(mode, a, b) {
  if (![...a, ...b].every(Number.isFinite) || [a[1], b[1]].some((lat) => Math.abs(lat) > 90)) return;
  if (mode === "near") {
    const km = rounded(radius(a, b));
    if (Number(km) > 0) return `near:${[a[1], wrap(a[0]), Number(km)].map(rounded).join(",")}`;
  } else if (mode === "bbox") {
    const [left, right] = [a[0], b[0]].sort((x, y) => x - y);
    const [south, north] = [a[1], b[1]].sort((x, y) => x - y).map(rounded);
    const normal = (lon) => {
      const angle = rounded(wrap(lon));
      return angle === "180" ? "-180" : angle;
    };
    const [west, east] = right - left >= 360 ? ["-180", "180"] : [normal(left), normal(right)];
    if (west !== east && south !== north) return `bbox:${[west, south, east, north].join(",")}`;
  }
}

/** The position grid owns input; the optional MapLibre canvas follows its camera only. */
export function drawArea(map, { apply, signal }) {
  const layer = svg("svg", { "aria-hidden": "true", style: { "pointer-events": "none" } });
  const status = h("small", { class: "quiet", role: "status" });
  const box = button("Draw box", () => start("bbox", box), { cls: "small", pressed: false });
  const circle = button("Draw radius", () => start("near", circle), { cls: "small", pressed: false });
  const controls = h("div", { class: "map-controls", role: "group", "aria-label": "Draw a search area" }, box, circle, status);
  let mode, startAt, cursor, pointer, view, opener, suppressClick;

  const clamp = (v, max) => Math.min(max, Math.max(0, v));
  const screenPoint = (x, y) => [clamp(x, map.clientWidth), clamp(y, map.clientHeight)];
  function at(event) {
    const bounds = map.getBoundingClientRect();
    return screenPoint(event.clientX - bounds.left - map.clientLeft, event.clientY - bounds.top - map.clientTop);
  }
  function location([x, y]) {
    const { left, top, world } = view;
    return [(x - left) / world * 360 - 180, Math.atan(Math.sinh(Math.PI * (1 - 2 * (y - top) / world))) / RAD];
  }
  function project([lon, lat]) {
    const { left, top, world } = view;
    return [left + world * (lon + 180) / 360, top + world * (1 - Math.asinh(Math.tan(lat * RAD)) / Math.PI) / 2];
  }
  function outline() {
    if (!mode || !view) return;
    const style = { stroke: "currentColor", "stroke-width": 2, fill: "none" };
    const [cx, cy] = cursor;
    const origin = startAt || (pointer && location(pointer.at));
    const centre = origin && project(origin);
    const shapes = [];
    if (centre) {
      const [x, y] = centre;
      const end = location(cursor);
      const dash = { ...style, "stroke-dasharray": "6 4" };
      if (mode === "bbox") shapes.push(svg("rect", { ...dash,
        x: Math.min(x, cx), y: Math.min(y, cy), width: Math.abs(x - cx), height: Math.abs(y - cy),
      }));
      else {
        const angular = radius(origin, end) / EARTH_KM;
        const [lon, lat] = origin;
        const points = [];
        for (let i = 0; i < 72; i++) {
          const course = 2 * Math.PI * i / 72;
          const sin = Math.sin(lat * RAD), cos = Math.cos(lat * RAD);
          const y = Math.sin(angular) * cos * Math.cos(course) + sin * Math.cos(angular);
          const north = Math.asin(Math.min(1, Math.max(-1, y)));
          const east = Math.atan2(Math.sin(course) * Math.sin(angular) * cos, Math.cos(angular) - sin * Math.sin(north));
          const [px, py] = project([lon + east / RAD, north / RAD]);
          points.push(Number.isFinite(px) && Number.isFinite(py) ? [px, py].join(",") : "");
        }
        shapes.push(svg("polygon", { ...dash, points: points.join(" ") }));
      }
    }
    shapes.push(svg("circle", { ...style, cx, cy, r: 5 }));
    layer.replaceChildren(...shapes);
  }
  function stop(text, focus = true) {
    mode = startAt = pointer = undefined;
    box.setAttribute("aria-pressed", "false");
    circle.setAttribute("aria-pressed", "false");
    layer.replaceChildren();
    status.textContent = text;
    map.style.removeProperty("cursor");
    if (focus) opener?.focus({ preventScroll: true });
  }
  function start(kind, control) {
    if (mode === kind) return stop("Drawing cancelled.");
    if (!view) return;
    opener = control;
    mode = kind;
    startAt = pointer = undefined;
    cursor = [map.clientWidth / 2, map.clientHeight / 2];
    box.setAttribute("aria-pressed", String(mode === "bbox"));
    circle.setAttribute("aria-pressed", String(mode === "near"));
    map.style.setProperty("cursor", "crosshair");
    map.focus({ preventScroll: true });
    status.textContent = kind === "bbox" ? "Drag a box or choose two corners. With a keyboard, use arrows and Enter. Escape cancels."
      : "Drag from the centre or choose a centre and edge. With a keyboard, use arrows and Enter. Escape cancels.";
    outline();
  }
  function choose(end) {
    if (!startAt) startAt = location(end);
    else {
      const term = areaTerm(mode, startAt, location(end));
      if (term) {
        stop("Area selected.");
        apply(term);
        return;
      }
      status.textContent = "Choose a larger area. Escape cancels.";
      return;
    }
    status.textContent = mode === "bbox" ? "Choose the other corner." : "Choose a point on the edge.";
    outline();
  }

  const listen = (name, run) => map.addEventListener(name, run, { capture: true, signal });
  const take = (event) => { event.preventDefault(); event.stopImmediatePropagation(); };
  listen("pointerdown", (event) => {
    suppressClick = false;
    if (!mode || event.button !== 0 || !event.isPrimary) return;
    take(event);
    cursor = at(event);
    pointer = { id: event.pointerId, at: cursor };
    map.setPointerCapture(pointer.id);
    outline();
  });
  listen("pointermove", (event) => {
    if (!mode || (pointer && event.pointerId !== pointer.id)) return;
    take(event);
    cursor = at(event);
    outline();
  });
  listen("pointerup", (event) => {
    if (!mode || event.pointerId !== pointer?.id) return;
    take(event);
    suppressClick = true;
    cursor = at(event);
    const [x, y] = pointer.at;
    if (!startAt && Math.hypot(cursor[0] - x, cursor[1] - y) >= 4) startAt = location(pointer.at);
    pointer = undefined;
    choose(cursor);
  });
  listen("lostpointercapture", () => { if (pointer) { pointer = undefined; outline(); } });
  listen("click", (event) => { if (mode || suppressClick) take(event); });
  listen("wheel", (event) => { if (mode) take(event); });
  const shifts = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
  listen("keydown", (event) => {
    if (!mode || event.altKey || event.metaKey || event.ctrlKey) return;
    if (event.key === "Tab") return stop("Drawing cancelled.", false);
    if (event.key === "Escape") { take(event); stop("Drawing cancelled."); }
    else if (event.key === "Enter") {
      take(event);
      if (!event.repeat) choose(cursor);
    } else if (Object.hasOwn(shifts, event.key)) {
      take(event);
      const [dx, dy] = shifts[event.key], step = event.shiftKey ? 24 : 6;
      cursor = screenPoint(cursor[0] + dx * step, cursor[1] + dy * step);
      outline();
    } else if (event.key === "+" || event.key === "=" || event.key === "-") take(event);
  });
  return { layer, controls, active: () => Boolean(mode), camera(left, top, world) { view = { left, top, world }; outline(); } };
}
