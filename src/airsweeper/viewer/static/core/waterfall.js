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

function visible({ levels, tile }, view, preferred) {
  const wantT = (view.t1 - view.t0) / HEIGHT, wantF = (view.f1 - view.f0) / WIDTH;
  const choices = levels.map((level, index) => {
    const { row_seconds: dt, bin_hz: df, low_hz: centre } = level;
    const edge = centre - df / 2;
    const [a, b] = range(view.t0, view.t1, dt * tile, Math.ceil(level.rows / tile));
    const [c, d] = range(view.f0 - edge, view.f1 - edge, df * tile, Math.ceil(level.bins / tile));
    return { index, plane: level.planes.includes(preferred) ? preferred : level.planes[0], a, b, c, d,
      count: (b - a) * (d - c), coarse: dt > wantT || df > wantF };
  });
  const fitting = choices.filter((one) => one.count > 0 && one.count <= KEPT);
  return fitting.findLast((one) => !one.coarse) || fitting[0];
}

// A complete small plane has one scale and grid. Join it once, not once per slider
// input. Partial views keep the tile cache so moving one column never repacks a plane.
function joinPlane(tiles, rows, columns, edge) {
  const bytes = new Uint8Array(rows * columns);
  const across = Math.ceil(columns / edge);
  tiles.forEach((tile, i) => {
    const left = (i % across) * edge, top = Math.floor(i / across) * edge;
    const width = tile.about.columns;
    for (let y = 0; y < tile.about.rows; y++) {
      bytes.set(tile.bytes.subarray(y * width, (y + 1) * width), (top + y) * columns + left);
    }
  });
  return { bytes, about: { ...tiles[0].about, rows, columns } };
}

/** Load visible tiles only. One reader belongs to one recording; abort its view to stop the queue. */
export function tileReader(path, metadata) {
  const cache = new Map();
  let overview;
  return async (view, signal, show, preferred = "peak") => {
    const level = visible(metadata, view, preferred);
    if (!level) return false;
    const { index, plane, a, b, c, d } = level;
    const { rows, bins } = metadata.levels[index];
    // Bound the one extra retained plane to 4 MiB. Never request off-screen tiles.
    const whole = level.count > 1 && rows <= 2048 && bins <= 2048 && !a && !c
      && b * metadata.tile >= rows && d * metadata.tile >= bins;
    const parts = [], todo = [];
    for (let row = a; row < b; row++) {
      for (let col = c; col < d; col++) todo.push(`${index}/${plane}/${row}/${col}`);
    }
    let next = 0;
    const read = async () => {
      while (next < todo.length && !signal.aborted) {
        const i = next++, key = todo[i];
        const tile = cache.get(key) || await getTile(`${path}/${key}`, signal);
        if (signal.aborted) return;
        cache.delete(key);
        cache.set(key, tile);
        if (cache.size > KEPT) cache.delete(cache.keys().next().value);
        if (whole) parts[i] = tile;
        else show(tile);
      }
    };
    await Promise.all(Array.from({ length: Math.min(AT_ONCE, todo.length) }, read));
    if (whole && !signal.aborted) {
      if (!overview || overview.index !== index || overview.plane !== plane
          || parts.some((tile, i) => tile !== overview.parts[i])) {
        overview = { index, plane, parts, image: joinPlane(parts, rows, bins, metadata.tile) };
      }
      show(overview.image);
    }
    return plane;
  };
}

const MAPS = {
  Viridis: [[12, 5, 32], [57, 37, 104], [28, 113, 142], [66, 183, 124], [250, 233, 76]],
  Amber: [[15, 10, 19], [91, 25, 42], [190, 74, 37], [247, 164, 46], [255, 250, 186]],
  Grey: [[13, 15, 20], [245, 247, 248]],
  // Compact approximations interpolated into the same 256 colours for both painters.
  Turbo: [[48, 18, 59], [70, 105, 226], [40, 188, 235], [50, 242, 150], [164, 252, 60],
    [236, 208, 46], [251, 127, 32], [211, 46, 5], [122, 4, 3]],
  Magma: [[0, 0, 4], [29, 17, 71], [81, 18, 124], [131, 38, 129], [183, 55, 121],
    [231, 81, 99], [252, 137, 97], [254, 194, 135], [252, 253, 191]],
  Plasma: [[13, 8, 135], [76, 2, 161], [126, 3, 168], [170, 35, 149], [204, 71, 120],
    [230, 108, 92], [248, 149, 64], [253, 196, 40], [240, 249, 33]],
};
export const palettes = Object.keys(MAPS);

export function colours({ palette, floor, ceiling, contrast }, { level_low, level_step }) {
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

// One detached WebGL canvas serves all plots. Copy each finished tile immediately so that
// progressive loads, context loss and pixel readers all see a persistent 2D picture.
let renderTile;

function webglPainter() {
  const buffer = document.createElement("canvas");
  const gl = buffer.getContext("webgl2", { alpha: false, antialias: false, depth: false });
  if (!gl) return null;
  buffer.addEventListener("webglcontextlost", () => { renderTile = null; }, { once: true });
  const program = gl.createProgram();
  if (!program) return null;
  function attach(type, source) {
    const shader = gl.createShader(type);
    if (!shader) return;
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    gl.attachShader(program, shader);
    gl.deleteShader(shader);
  }
  // A single triangle covers the buffer. Texture row zero is the earliest time (top).
  attach(gl.VERTEX_SHADER, `#version 300 es
    void main() {
      vec2 p = vec2(gl_VertexID == 1 ? 3.0 : -1.0, gl_VertexID == 2 ? 3.0 : -1.0);
      gl_Position = vec4(p, 0.0, 1.0);
    }`);
  attach(gl.FRAGMENT_SHADER, `#version 300 es
    precision highp float;
    uniform highp sampler2D samples;
    uniform highp sampler2D lut;
    uniform vec2 scale;
    uniform float darkest, brightest, contrast;
    out vec4 colour;
    void main() {
      ivec2 p = ivec2(gl_FragCoord.xy);
      p.y = textureSize(samples, 0).y - 1 - p.y;
      float level = scale.x + round(texelFetch(samples, p, 0).r * 255.0) * scale.y;
      float strength = clamp((level - darkest) / max(1.0, brightest - darkest), 0.0, 1.0);
      float index = pow(strength, 1.0 / contrast) * 255.0;
      colour = texture(lut, vec2((index + 0.5) / 256.0, 0.5));
    }`);
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return null;
  gl.useProgram(program);
  gl.disable(gl.DITHER);
  gl.pixelStorei(gl.UNPACK_ALIGNMENT, 1); // edge tiles need not have four-byte rows
  const location = (name) => gl.getUniformLocation(program, name);
  gl.uniform1i(location("samples"), 0);
  gl.uniform1i(location("lut"), 1);
  const scale = location("scale"), darkest = location("darkest");
  const brightest = location("brightest"), contrast = location("contrast");
  const max = gl.getParameter(gl.MAX_TEXTURE_SIZE);
  function texture(filter) {
    const handle = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, handle);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, filter);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, filter);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    return handle;
  }
  gl.activeTexture(gl.TEXTURE1);
  texture(gl.LINEAR);
  let palette;
  const budget = 16 * 1024 * 1024;
  const tiles = new Map();
  let used = 0;
  return ({ bytes, about }, settings) => {
    const { rows, columns, level_low, level_step } = about;
    if (gl.isContextLost() || rows > max || columns > max || bytes.length > budget) return null;
    if (buffer.width !== columns) buffer.width = columns;
    if (buffer.height !== rows) buffer.height = rows;
    if (gl.drawingBufferWidth !== columns || gl.drawingBufferHeight !== rows) return null;
    gl.viewport(0, 0, columns, rows);
    if (palette !== settings.palette) {
      palette = settings.palette;
      const ramp = colours({ palette, floor: 0, ceiling: 255, contrast: 1 },
        { level_low: 0, level_step: 1 });
      gl.activeTexture(gl.TEXTURE1);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA8, 256, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE,
        new Uint8Array(new Uint8ClampedArray(ramp.flat()).buffer));
    }
    gl.activeTexture(gl.TEXTURE0);
    let handle = tiles.get(bytes);
    if (handle) {
      tiles.delete(bytes);
      gl.bindTexture(gl.TEXTURE_2D, handle);
    } else {
      // Raw redraws can be much larger than stored tiles. Bound both retained copies.
      while (tiles.size && (tiles.size >= KEPT || used + bytes.length > budget)) {
        const [old, texture] = tiles.entries().next().value;
        gl.deleteTexture(texture);
        tiles.delete(old);
        used -= old.length;
      }
      handle = texture(gl.NEAREST);
      gl.texImage2D(gl.TEXTURE_2D, 0, gl.R8, columns, rows, 0, gl.RED, gl.UNSIGNED_BYTE, bytes);
      used += bytes.length;
    }
    tiles.set(bytes, handle);
    gl.uniform2f(scale, level_low, level_step);
    gl.uniform1f(darkest, settings.floor);
    gl.uniform1f(brightest, settings.ceiling);
    gl.uniform1f(contrast, settings.contrast);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    if (gl.getError() !== gl.NO_ERROR || gl.isContextLost()) {
      renderTile = null;
      return null;
    }
    return buffer;
  };
}

/** Paint a single piece at its measured coordinates without stretching it to the view bounds. */
export function painter(canvas) {
  const buffer = document.createElement("canvas"), pixels = buffer.getContext("2d");
  const ctx = canvas.getContext("2d");
  const ratio = Math.min(3, Math.max(1, globalThis.devicePixelRatio || 1));
  canvas.width = Math.round(WIDTH * ratio);
  canvas.height = Math.round(HEIGHT * ratio);
  if (ratio !== 1) ctx.scale(canvas.width / WIDTH, canvas.height / HEIGHT);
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
    ctx.imageSmoothingEnabled = false;
    if (renderTile === undefined) renderTile = webglPainter();
    const rendered = renderTile?.(tile, settings);
    if (rendered) {
      ctx.drawImage(rendered, at, then, wide, deep);
      return;
    }
    // Pack both sides through the same native byte order. One assignment per pixel
    // avoids a typed-array method call for each sample on the Canvas fallback.
    const rgb = new Uint32Array(new Uint8ClampedArray(colours(settings, about).flat()).buffer);
    if (buffer.width !== columns) buffer.width = columns;
    if (buffer.height !== rows) buffer.height = rows;
    const image = pixels.createImageData(columns, rows);
    const rgba = new Uint32Array(image.data.buffer);
    for (let i = 0; i < bytes.length; i++) rgba[i] = rgb[bytes[i]];
    pixels.putImageData(image, 0, 0);
    ctx.drawImage(buffer, at, then, wide, deep);
  };
}
