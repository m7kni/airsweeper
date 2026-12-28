// Local Protomaps vector tiles. Never use links, markup or fonts from the archive.
import { localArchive } from "./archive.js";
import { renderer } from "./gl.js";

const light = {
  fills: { earth: "#f5f3ed", urban: "#e5e2dc", green: "#d2e5cc", water: "#bfdde9", buildings: "#d5d3cd" },
  roads: "#bcb9af", main: "#c19b74", text: "#4f5052",
};
const dark = {
  fills: { earth: "#293440", urban: "#384450", green: "#24443e", water: "#102638", buildings: "#475460" },
  roads: "#647383", main: "#ab896a", text: "#e0e7ee",
};
const strokes = { river: 2, roads: 1, main: 2 };
const green = new Set(["park", "forest", "wood", "grass", "meadow", "recreation_ground"]);

// Decode once. Keep geometry in a unit square so it scales with the points between zoom levels.
function decode(layers, vector) {
  const paths = {}, names = [];
  for (const name of ["earth", "landuse", "water", "buildings", "roads", "places"]) {
    if (vector && name !== "places") continue;
    const layer = layers[name];
    if (!layer) continue;
    const unit = 1 / layer.extent;
    for (let i = 0; i < layer.length; i++) {
      const feature = layer.feature(i);
      const { kind, name: text, min_zoom: rank } = feature.properties;
      if (name === "places") {
        if (feature.type !== 1 || !text) continue;
        const [[{ x, y }]] = feature.loadGeometry();
        if (x >= 0 && y >= 0 && x < layer.extent && y < layer.extent) {
          names.push({ x: x * unit, y: y * unit, text, rank: rank || 0 });
        }
        continue;
      }
      let style = name;
      if (name === "landuse") {
        if (green.has(kind)) style = "green";
        else if (kind === "residential" || kind === "industrial") style = "urban";
        else continue;
      }
      if (name === "water" && feature.type === 2) style = "river";
      if (name === "roads" && (kind === "highway" || kind === "major_road")) style = "main";
      if (feature.type !== (strokes[style] ? 2 : 3)) continue;
      const path = paths[style] ??= new Path2D();
      for (const [first, ...rest] of feature.loadGeometry()) {
        path.moveTo(first.x * unit, first.y * unit);
        for (const p of rest) path.lineTo(p.x * unit, p.y * unit);
      }
    }
  }
  return { paths, names };
}

function paint(ctx, { paths, names }, left, top, size, labels, palette) {
  const { fills } = palette;
  ctx.save();
  ctx.beginPath();
  ctx.rect(Math.round(left), Math.round(top), Math.round(left + size) - Math.round(left),
    Math.round(top + size) - Math.round(top));
  ctx.clip();
  ctx.fillStyle = fills.water;
  ctx.fillRect(0, 0, ctx.canvas.width, ctx.canvas.height);
  ctx.translate(left, top);
  ctx.scale(size, size);
  for (const [key, colour] of Object.entries(fills)) {
    ctx.fillStyle = colour;
    if (paths[key]) ctx.fill(paths[key]);
  }
  for (const [key, width] of Object.entries(strokes)) {
    ctx.strokeStyle = key === "river" ? fills.water : palette[key];
    ctx.lineWidth = width / size;
    if (paths[key]) ctx.stroke(paths[key]);
  }
  ctx.restore();
  for (const label of names) labels.push({ ...label, x: left + label.x * size, y: top + label.y * size });
}

function places(ctx, labels, zoom, { fills, text }) {
  ctx.font = "500 12px system-ui";
  ctx.textAlign = "center";
  ctx.lineWidth = 3;
  ctx.strokeStyle = fills.earth;
  ctx.fillStyle = text;
  const used = [];
  for (const { x, y, text, rank } of labels.sort((a, b) => a.rank - b.rank)) {
    if (rank > zoom + 1 || x < 0 || x > ctx.canvas.clientWidth || y < 0 || y > ctx.canvas.clientHeight) continue;
    const half = ctx.measureText(text).width / 2 + 5;
    if (used.some((p) => Math.abs(p.y - y) < 16 && Math.abs(p.x - x) < half + p.half)) continue;
    used.push({ x, y, half });
    ctx.strokeText(text, x, y);
    ctx.fillText(text, x, y);
  }
}

/** Read only the visible tiles. A missing archive or tile leaves the grid underneath visible. */
export function background(canvas, credit, status, redraw, signal) {
  const cache = new Map();
  let archive, vector, previous = [];
  const text = canvas.cloneNode();
  const system = matchMedia("(prefers-color-scheme: dark)");
  localArchive(signal).then(async (found) => {
    if (signal.aborted) return;
    if (!found) {
      status.textContent = "Grid only. No local map installed.";
      return;
    }
    vector = await renderer(canvas, found, green, signal, redraw, () => {
      vector = undefined;
      cache.clear();
      previous = [];
      redraw();
    });
    if (signal.aborted) return;
    canvas.nextElementSibling.after(text);
    archive = found;
    status.hidden = true;
    system.addEventListener("change", redraw, { signal });
    const theme = new MutationObserver(redraw);
    theme.observe(document.documentElement, { attributeFilter: ["data-theme"] });
    signal.addEventListener("abort", () => theme.disconnect(), { once: true });
    redraw();
  }).catch(() => {
    if (!signal.aborted) status.textContent = "Grid only. Cannot read the local map.";
  });

  function tile(z, x, y) {
    const key = `${z}/${x}/${y}`;
    if (!cache.has(key)) {
      cache.set(key, undefined);
      archive.layers(z, x, y).then((result) => {
        if (signal.aborted || !cache.has(key)) return;
        cache.set(key, result ? decode(result, vector) : null);
        redraw();
      }).catch(() => {
        if (signal.aborted) return;
        cache.set(key, null);
        redraw();
      });
    }
    return cache.get(key);
  }

  return (left, top, world, width, height) => {
    if (!archive) return;
    const preference = document.documentElement.dataset.theme;
    const palette = (preference ? preference === "dark" : system.matches) ? dark : light;
    const zoom = Math.log2(world / 512);
    const z = Math.max(0, Math.min(archive.maxZoom, Math.round(zoom)));
    const n = 2 ** z, size = world / n;
    const visible = [], labels = [];
    let pending = false;
    for (let y = Math.max(0, Math.floor(-top / size)); y < n && y * size + top < height; y++) {
      for (let x = Math.floor(-left / size); x * size + left < width; x++) {
        const found = tile(z, (x % n + n) % n, y);
        if (found === undefined) pending = true;
        if (found) visible.push({ found, x, y, n });
      }
    }
    // Keep the last tiles moving under the pointer until the next zoom level arrives.
    if (!pending || !previous.length || previous[0].n === n) previous = visible;
    const ctx = canvas.getContext("2d");
    canvas.width = width * devicePixelRatio;
    canvas.height = height * devicePixelRatio;
    ctx.scale(canvas.width / width, canvas.height / height);
    for (const tile of previous) {
      const step = world / tile.n;
      paint(ctx, tile.found, tile.x * step + left, tile.y * step + top, step, labels, palette);
    }
    vector?.(left, top, world, width, height, palette);
    text.width = canvas.width;
    text.height = canvas.height;
    const overlay = text.getContext("2d");
    overlay.scale(text.width / width, text.height / height);
    places(overlay, labels, zoom, palette);
    credit.hidden = !previous.length;
    while (cache.size > 64) cache.delete(cache.keys().next().value);
  };
}
