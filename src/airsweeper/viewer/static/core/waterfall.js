// A viewport uses seconds from the recording start and Hz, with time going down the page.
// It knows nothing about items or storage policy. The screen supplies authorised pictures and marks.
import { getTile } from "./api.js";

export const WIDTH = 1000, HEIGHT = 440;
const KEPT = 48, AT_ONCE = 4;
const clamp = (value, low, high) => Math.max(low, Math.min(high, value));

function fit(lo, hi, a, b, minimum) {
  const span = Math.min(b - a, Math.max(minimum, hi - lo));
  const start = clamp((lo + hi - span) / 2, a, b - span);
  return [start, start + span];
}

/** Keep a requested viewport inside its recording, without changing its span at an edge. */
export function fitView(view, bounds) {
  const [t0, t1] = fit(view.t0, view.t1, bounds.t0, bounds.t1, 0.001);
  const [f0, f1] = fit(view.f0, view.f1, bounds.f0, bounds.f1, 1);
  return { t0, t1, f0, f1 };
}

/** Transform points, sizes and hit tests on the same coordinate system as the picture. */
export function axes({ t0, t1, f0, f1 }) {
  return {
    x: (hz) => WIDTH * (hz - f0) / (f1 - f0),
    y: (second) => HEIGHT * (second - t0) / (t1 - t0),
    hz: (x) => f0 + x / WIDTH * (f1 - f0),
    second: (y) => t0 + y / HEIGHT * (t1 - t0),
  };
}

/** Scale both axes about a point, or about the middle when using the keyboard. */
export function zoomView(view, factor, x = WIDTH / 2, y = HEIGHT / 2) {
  const { hz, second } = axes(view);
  const f = hz(x), t = second(y);
  return {
    f0: f + (view.f0 - f) * factor, f1: f + (view.f1 - f) * factor,
    t0: t + (view.t0 - t) * factor, t1: t + (view.t1 - t) * factor,
  };
}

/** Shift the view by a fraction of its size. */
export function panView(view, across, down) {
  const f = (view.f1 - view.f0) * across, t = (view.t1 - view.t0) * down;
  return { f0: view.f0 + f, f1: view.f1 + f, t0: view.t0 + t, t1: view.t1 + t };
}

function range(first, last, step, count) {
  return [clamp(Math.floor(first / step), 0, count), clamp(Math.ceil(last / step), 0, count)];
}

function visible({ levels, tile }, view) {
  const wantT = (view.t1 - view.t0) / HEIGHT, wantF = (view.f1 - view.f0) / WIDTH;
  const choices = levels.map((level, index) => {
    const { row_seconds: dt, bin_hz: df, low_hz: centre } = level;
    const edge = centre - df / 2;
    const [a, b] = range(view.t0, view.t1, dt * tile, Math.ceil(level.rows / tile));
    const [c, d] = range(view.f0 - edge, view.f1 - edge, df * tile, Math.ceil(level.bins / tile));
    return { index, plane: level.planes.includes("peak") ? "peak" : "mean", a, b, c, d,
      count: (b - a) * (d - c), coarse: dt > wantT || df > wantF };
  });
  const fitting = choices.filter((one) => one.count > 0 && one.count <= KEPT);
  return fitting.findLast((one) => !one.coarse) || fitting[0];
}

/** Load visible tiles only. One reader belongs to one recording; abort its view to stop the queue. */
export function tileReader(path, metadata) {
  const cache = new Map();
  return async (view, signal, show) => {
    const level = visible(metadata, view);
    if (!level) return false;
    const { index, plane, a, b, c, d } = level;
    const todo = [];
    for (let row = a; row < b; row++) {
      for (let col = c; col < d; col++) todo.push(`${index}/${plane}/${row}/${col}`);
    }
    let next = 0;
    const read = async () => {
      while (next < todo.length && !signal.aborted) {
        const key = todo[next++];
        const tile = cache.get(key) || await getTile(`${path}/${key}`, signal);
        if (signal.aborted) return;
        cache.delete(key);
        cache.set(key, tile);
        if (cache.size > KEPT) cache.delete(cache.keys().next().value);
        show(tile);
      }
    };
    await Promise.all(Array.from({ length: Math.min(AT_ONCE, todo.length) }, read));
    return true;
  };
}

const MAPS = {
  Viridis: [[12, 5, 32], [57, 37, 104], [28, 113, 142], [66, 183, 124], [250, 233, 76]],
  Amber: [[15, 10, 19], [91, 25, 42], [190, 74, 37], [247, 164, 46], [255, 250, 186]],
  Grey: [[13, 15, 20], [245, 247, 248]],
};
export const palettes = Object.keys(MAPS);

function colours({ palette, floor, ceiling, contrast }, { level_low, level_step }) {
  const stops = MAPS[palette];
  return Array.from({ length: 256 }, (_, byte) => {
    const level = level_low + byte * level_step;
    const strength = clamp((level - floor) / Math.max(1, ceiling - floor), 0, 1);
    const n = strength ** (1 / contrast) * (stops.length - 1);
    const a = stops[Math.floor(n)], b = stops[Math.ceil(n)];
    return [...a.map((value, c) => value + (b[c] - value) * (n % 1)), 255];
  });
}

/** Quantised picture returned by the raw redraw endpoint, on the same axes as a tile. */
export function rawPicture(about) {
  return { about, bytes: Uint8Array.from(atob(about.values), (one) => one.charCodeAt(0)) };
}

/** Paint a single piece at its measured coordinates without stretching it to the view bounds. */
export function painter(canvas) {
  const buffer = document.createElement("canvas"), pixels = buffer.getContext("2d");
  const ctx = canvas.getContext("2d");
  return (tile, view, settings) => {
    if (!tile) {
      ctx.clearRect(0, 0, WIDTH, HEIGHT);
      return;
    }
    const { bytes, about } = tile;
    const { rows, columns, low_hz, bin_hz, first_row_second, row_seconds } = about;
    const { x, y } = axes(view);
    const at = x(low_hz - bin_hz / 2), then = y(first_row_second - row_seconds / 2);
    const wide = x(low_hz + (columns - 0.5) * bin_hz) - at;
    const deep = y(first_row_second + (rows - 0.5) * row_seconds) - then;
    const rgb = colours(settings, about);
    buffer.width = columns;
    buffer.height = rows;
    const image = pixels.createImageData(columns, rows);
    for (let i = 0; i < bytes.length; i++) image.data.set(rgb[bytes[i]], i * 4);
    pixels.putImageData(image, 0, 0);
    ctx.imageSmoothingEnabled = false;
    ctx.drawImage(buffer, at, then, wide, deep);
  };
}
