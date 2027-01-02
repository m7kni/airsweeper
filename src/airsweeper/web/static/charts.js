// Two charts on canvas: a spectrum that can leave out the parts that were never recorded, and a waterfall.

const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
export const mhz = (hz, digits = 4) => (hz / 1e6).toFixed(digits);

export function width(hz) {
  if (hz >= 1e6) return `${(hz / 1e6).toFixed(hz >= 1e7 ? 0 : 2)} MHz`;
  return hz >= 1000 ? `${(hz / 1000).toFixed(hz >= 1e5 ? 0 : 1)} kHz` : `${Math.round(hz)} Hz`;
}

function sheet(canvas, height) {
  const scale = window.devicePixelRatio || 1;
  const across = canvas.clientWidth || canvas.parentElement.clientWidth || 800;
  canvas.style.height = `${height}px`;
  canvas.width = Math.round(across * scale);
  canvas.height = Math.round(height * scale);
  const pen = canvas.getContext("2d");
  pen.scale(scale, scale);
  pen.font = "12px system-ui, sans-serif";
  return [pen, across];
}

function steps(low, high, most) {
  const rough = (high - low) / Math.max(1, most);
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = [1, 2, 5, 10].map((n) => n * power).find((n) => n >= rough);
  const out = [];
  for (let at = Math.ceil(low / step) * step; at <= high; at += step) out.push(at);
  return [out, step];
}

// Joins the recorded slices into stretches. With show = "recorded" the gaps between them take no room.
export function stretches(slices, low, high, squeeze) {
  const parts = [];
  const start = (s) => s.centre_hz - s.usable_hz / 2;
  for (const s of [...slices].sort((a, b) => start(a) - start(b))) {
    const from = Math.max(low || 0, start(s));
    const to = Math.min(high || Infinity, s.centre_hz + s.usable_hz / 2);
    if (from >= to) continue;
    const last = parts.at(-1);
    if (last && from <= last.high) last.high = Math.max(last.high, to);
    else parts.push({ low: from, high: to });
  }
  if (squeeze || !parts.length) return parts;
  return [{ low: low || parts[0].low, high: high || parts.at(-1).high }];
}

export class Spectrum {
  constructor(host, { onRange, onSignal }) {
    this.host = host;
    this.canvas = document.createElement("canvas");
    this.canvas.setAttribute("role", "img");
    this.canvas.setAttribute("aria-label", "Spectrum. Use the table below to filter the signals by text.");
    this.tip = document.createElement("div");
    this.tip.className = "tip spectrum-tip";
    this.tip.hidden = true;
    host.replaceChildren(this.canvas, this.tip);
    this.onRange = onRange;
    this.onSignal = onSignal;
    this.canvas.addEventListener("pointermove", (e) => this.move(e));
    this.canvas.addEventListener("pointerleave", () => { this.tip.hidden = true; });
    this.canvas.addEventListener("pointerdown", (e) => {
      if (!this.parts?.length) return;
      this.from = this.place(e);
      this.canvas.setPointerCapture(e.pointerId);
    });
    this.canvas.addEventListener("pointerup", (e) => this.release(e));
    this.canvas.addEventListener("pointercancel", () => this.unselect());
  }

  place(e) { return Math.min(this.right, Math.max(this.left, e.clientX - this.canvas.getBoundingClientRect().left)); }

  draw(parts, spectra, signals, bands = []) {
    if (parts !== this.parts) this.tip.hidden = true;
    Object.assign(this, { parts, spectra, signals, bands });
    this.canvas.hidden = !parts.length;
    if (!parts.length) {
      this.unselect();
      this.tip.hidden = true;
      this.marks = [];
      return;
    }
    // Leave room below the signal marks so late band data does not move the plot or table.
    const [pen, across] = sheet(this.canvas, 320);
    this.left = 34;
    this.right = across - 4;
    this.bottom = 218;
    this.top = 10;
    const gap = parts.length > 1 ? 6 : 0;
    const room = this.right - this.left - gap * (parts.length - 1);
    const total = parts.reduce((sum, p) => sum + p.high - p.low, 0);
    let x = this.left;
    for (const p of parts) {
      p.x = x;
      p.w = (room * (p.high - p.low)) / total;
      x += p.w + gap;
    }
    const highest = Math.max(20, ...spectra.flatMap((s) => s.top.filter((v) => v !== null)));
    const y = (db) => this.bottom - (Math.max(0, db) / (highest * 1.05)) * (this.bottom - this.top);
    pen.lineWidth = 1;
    for (const db of steps(0, highest, 5)[0]) {
      pen.strokeStyle = css(db === 0 ? "--axis" : "--grid");
      pen.beginPath(); pen.moveTo(this.left, y(db)); pen.lineTo(this.right, y(db)); pen.stroke();
      pen.fillStyle = css("--ink-2"); pen.textAlign = "right"; pen.textBaseline = "middle";
      pen.fillText(db, this.left - 6, y(db));
    }
    parts.forEach((p, i) => {
      const s = spectra[i];
      const at = (n) => p.x + ((n + 0.5) / s.top.length) * p.w;
      pen.fillStyle = css("--wash");
      pen.strokeStyle = css("--named");
      pen.lineWidth = 1.25;
      pen.lineJoin = "round";
      let open = false;
      const line = new Path2D(), area = new Path2D();
      s.top.forEach((v, n) => {
        if (v === null) { if (open) area.lineTo(at(n - 1), this.bottom); open = false; return; }
        if (!open) { line.moveTo(at(n), y(v)); area.moveTo(at(n), this.bottom); open = true; } else line.lineTo(at(n), y(v));
        area.lineTo(at(n), y(v));
      });
      if (open) area.lineTo(at(s.top.length - 1), this.bottom);
      pen.fill(area);
      pen.stroke(line);
      this.labels(pen, p, parts.length);
    });
    // marks for signals, in up to four rows so that neighbours stay apart
    const rows = [0, 0, 0, 0];
    const minMark = 8;
    this.marks = [];
    for (const s of signals) {
      const p = parts.find((q) => s.centre_hz >= q.low && s.centre_hz <= q.high);
      if (!p) continue;
      const w = Math.max(minMark, (s.width_hz / (p.high - p.low)) * p.w);
      const centre = p.x + ((s.centre_hz - p.low) / (p.high - p.low)) * p.w;
      // Keep the full minimum mark visible even at the right edge.
      const x0 = Math.min(this.right - minMark, Math.max(this.left, centre - w / 2));
      let row = rows.findIndex((end) => end < x0 - 2);
      if (row < 0) row = 3;
      rows[row] = x0 + w;
      const mark = { x: x0, y: 244 + row * 13, w: Math.min(w, this.right - x0), h: 9, s };
      this.marks.push(mark);
      drawSignalMark(pen, mark);
    }
    if (bands.length) for (const p of parts) this.bandStrip(pen, p);
  }

  bandStrip(pen, p) {
    const px = (hz) => p.x + ((hz - p.low) / (p.high - p.low)) * p.w;
    const background = css("--grid"), ink = css("--ink");
    pen.textAlign = "center";
    pen.textBaseline = "middle";
    for (const band of this.bands) {
      const low = Math.max(p.low, band.low_hz), high = Math.min(p.high, band.high_hz);
      if (low >= high) continue;
      const x = px(low), w = px(high) - x;
      const inset = Math.min(0.5, w / 3);
      pen.fillStyle = background;
      pen.fillRect(x + inset, 300, w - 2 * inset, 18);
      if (pen.measureText(band.name).width + 8 <= w) {
        pen.fillStyle = ink;
        pen.fillText(band.name, x + w / 2, 309);
      }
    }
  }

  labels(pen, p, count) {
    pen.fillStyle = css("--ink-2");
    pen.textBaseline = "top";
    if (p.w < 34) return;
    if (count > 4 || p.w < 150) {
      pen.textAlign = "center";
      const middle = (p.low + p.high) / 2e6;
      pen.fillText(middle.toFixed(p.w > 60 ? 1 : 0), p.x + p.w / 2, this.bottom + 6);
      return;
    }
    const [ticks, step] = steps(p.low / 1e6, p.high / 1e6, p.w / 90);
    const digits = Math.max(0, -Math.floor(Math.log10(step) + 1e-9));
    pen.textAlign = "center";
    for (const t of ticks) {
      const x = p.x + ((t * 1e6 - p.low) / (p.high - p.low)) * p.w;
      if (x > p.x + 16 && x < p.x + p.w - 16) pen.fillText(t.toFixed(digits), x, this.bottom + 6);
    }
  }

  hz(x, p = this.parts.find((q) => x <= q.x + q.w) || this.parts.at(-1)) {
    return p.low + (Math.min(p.w, Math.max(0, x - p.x)) / p.w) * (p.high - p.low);
  }

  under(e) {
    const box = this.canvas.getBoundingClientRect();
    const x = e.clientX - box.left, y = e.clientY - box.top;
    return (this.marks || []).findLast((m) => x >= m.x - 3 && x <= m.x + m.w + 3 && y >= m.y - 3 && y <= m.y + m.h + 3);
  }

  move(e) {
    if (!this.parts?.length) return;
    const x = this.place(e);
    if (this.from !== undefined && Math.abs(x - this.from) > 4) {
      if (!this.box) { this.box = document.createElement("div"); this.box.className = "select"; this.host.append(this.box); }
      this.box.style.left = `${Math.min(x, this.from)}px`;
      this.box.style.width = `${Math.abs(x - this.from)}px`;
    }
    const mark = this.under(e);
    this.canvas.style.cursor = mark ? "pointer" : "crosshair";
    const lines = mark ? signalReading(mark.s) : this.reading(x);
    this.tip.replaceChildren(...lines.flatMap((t, i) => [i ? document.createElement("br") : "", i ? t : Object.assign(document.createElement("b"), { textContent: t })]));
    this.tip.hidden = false;
    const tipWidth = this.tip.offsetWidth;
    const maxLeft = this.host.clientWidth - tipWidth;
    const preferred = x + 12 > maxLeft ? x - tipWidth - 12 : x + 12;
    this.tip.style.left = `${Math.max(0, Math.min(maxLeft, preferred))}px`;
    this.tip.style.top = mark ? "170px" : "14px";
  }

  reading(x) {
    const i = this.parts.findIndex((p) => x >= p.x && x <= p.x + p.w);
    if (i < 0) return ["Not recorded"];
    const p = this.parts[i], s = this.spectra[i], hz = this.hz(x, p);
    const n = Math.min(s.top.length - 1, Math.floor(((hz - p.low) / (p.high - p.low)) * s.top.length));
    const lines = [`${mhz(hz, 3)} MHz`];
    const band = this.bands.find((b) => hz >= b.low_hz && hz < b.high_hz);
    if (band) lines.push(band.name);
    if (s.top[n] === null) lines.push("not recorded");
    else lines.push(`highest ${s.top[n]} dB over the noise`, `mean ${s.mean[n]} dB`);
    return lines;
  }

  unselect() { this.from = undefined; this.box?.remove(); this.box = null; }

  release(e) {
    const from = this.from, to = this.place(e);
    this.unselect();
    if (from === undefined) return;
    if (Math.abs(to - from) > 8) this.onRange(Math.round(this.hz(Math.min(from, to))), Math.round(this.hz(Math.max(from, to))));
    else { const mark = this.under(e); if (mark) this.onSignal(mark.s.id); }
  }
}

// The legend groups interference and receiver artefacts under the same visual mark.
const categories = {
  signal: { kind: "named", name: "Named signal" },
  unknown: { kind: "unknown", name: "Unknown signal" },
  interference: { kind: "interference", name: "Interference" },
  artefact: { kind: "interference", name: "Receiver artefact" },
};

export function signalCategory(s) {
  return s.type ? categories[s.type.kind] ?? categories.interference : categories.unknown;
}

function signalReading(s) {
  const { name } = signalCategory(s);
  const title = s.type?.label ?? (s.hint ? `${name}, perhaps ${s.hint.label}` : name);
  const certainty = s.certainty + (s.disputed ? " (disputed)" : "");
  const lines = [title, `${mhz(s.centre_hz)} MHz, ${width(s.width_hz)} wide`, s.type ? `${name}, ${certainty}` : certainty];
  if (s.suspect) lines.push(s.suspect);
  if (s.possible_overload) lines.push("Clipped capture only. This signal may be an overload product.");
  return lines;
}

function drawSignalMark(pen, { x, y, w, h, s }) {
  const { kind } = signalCategory(s);
  const colour = css(`--${kind}`);
  if (kind === "interference") {
    pen.fillStyle = colour;
    pen.fillRect(x, y + 3, w, 3);
  } else if (kind === "unknown") {
    pen.strokeStyle = colour;
    pen.lineWidth = 2;
    pen.beginPath(); pen.roundRect(x + 1, y + 1, w - 2, h - 2, 2); pen.stroke();
  } else {
    pen.fillStyle = colour;
    pen.beginPath(); pen.roundRect(x, y, w, h, 3); pen.fill();
  }
}

const RAMP = ["#0b1a30", "#0e3d7e", "#1757ac", "#257de0", "#519ced", "#9dc8f7", "#cce3fd", "#ffffff"];

function shades(floor, ceiling) {
  const rgb = RAMP.map((hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16)));
  return Array.from({ length: 256 }, (_, v) => {
    const db = v / 2 - 10; // the levels start 10 dB under the noise
    const at = Math.min(1, Math.max(0, (db - floor) / (ceiling - floor))) * (rgb.length - 1);
    const i = Math.min(rgb.length - 2, Math.floor(at));
    return rgb[i].map((c, k) => Math.round(c + (rgb[i + 1][k] - c) * (at - i)));
  });
}

// Draw the current API range, with observation edges as brackets above the picture.
export function waterfall(host, marks, onRange, floor, ceiling) {
  const canvas = document.createElement("canvas");
  canvas.className = "waterfall";
  canvas.setAttribute("role", "img");
  const tip = document.createElement("div");
  tip.className = "tip waterfall-tip";
  const selection = document.createElement("div");
  selection.className = "select";
  tip.hidden = selection.hidden = true;
  host.replaceChildren(canvas, tip, selection);
  const left = 44, top = 14, high = 240;
  let data, levels, small, w, drag;
  const hz = (x) => data.low + (x / w) * (data.high - data.low);
  const px = (hz) => left + ((hz - data.low) / (data.high - data.low)) * w;
  const clamp = (x) => Math.min(w, Math.max(0, x));

  function paint() {
    const [pen, across] = sheet(canvas, high + top + 24);
    w = Math.max(1, across - left - 4);
    pen.imageSmoothingEnabled = false;
    pen.drawImage(small, left, top, w, high);
    pen.fillStyle = css("--warn");
    for (const [at] of data.gaps) pen.fillRect(left, top + Math.min(high - 1, (at / data.seconds) * high), w, 1);
    pen.fillStyle = css("--ink-2");
    pen.textBaseline = "top"; pen.textAlign = "center";
    const [ticks, step] = steps(data.low / 1e6, data.high / 1e6, w / 100);
    const digits = Math.max(0, -Math.floor(Math.log10(step) + 1e-9));
    for (const t of ticks) {
      const x = px(t * 1e6);
      if (x > left + 20 && x < left + w - 20) pen.fillText(t.toFixed(digits), x, top + high + 6);
    }
    pen.textAlign = "right"; pen.textBaseline = "middle";
    for (const s of steps(0, data.seconds, 5)[0]) pen.fillText(`${+s.toFixed(2)} s`, left - 6, Math.max(top + 6, Math.min(top + high - 6, top + (s / data.seconds) * high)));
    pen.fillStyle = css("--unknown");
    for (const m of marks) {
      if (m.high_hz <= data.low || m.low_hz >= data.high) continue;
      const x1 = Math.min(left + w, px(m.high_hz));
      const x0 = Math.max(left, Math.min(px(m.low_hz), x1 - 2));
      pen.fillRect(x0, top - 7, Math.max(Math.min(2, w), x1 - x0), 4);
    }
    tip.hidden = true;
    clearDrag();
  }

  function recolour() {
    const table = shades(floor, ceiling);
    const image = new ImageData(data.columns, data.rows);
    levels.forEach((v, i) => {
      const n = i * 4, [r, g, b] = table[v];
      image.data[n] = r; image.data[n + 1] = g; image.data[n + 2] = b; image.data[n + 3] = 255;
    });
    small.getContext("2d").putImageData(image, 0, 0);
    paint();
  }

  function show(next) {
    data = next;
    canvas.setAttribute("aria-label", `Waterfall from ${mhz(data.low)} to ${mhz(data.high)} MHz over ${+data.seconds.toFixed(2)} seconds`);
    levels = Uint8Array.from(atob(data.levels), (c) => c.charCodeAt(0));
    small = new OffscreenCanvas(data.columns, data.rows);
    recolour();
  }

  function position(e) {
    const box = canvas.getBoundingClientRect();
    return [e.clientX - box.left - left, e.clientY - box.top - top];
  }
  function inside(x, y) { return x >= 0 && x < w && y >= 0 && y < high; }
  function clearDrag() { drag = undefined; selection.hidden = true; }

  canvas.addEventListener("pointerdown", (e) => {
    const [x, y] = position(e);
    if (drag || e.button !== 0 || !inside(x, y)) return;
    drag = { id: e.pointerId, x };
    canvas.setPointerCapture(e.pointerId);
    tip.hidden = true;
  });
  canvas.addEventListener("pointermove", (e) => {
    const [x, y] = position(e);
    if (drag) {
      if (drag.id !== e.pointerId) return;
      const end = clamp(x);
      selection.style.left = `${left + Math.min(drag.x, end)}px`;
      selection.style.width = `${Math.abs(end - drag.x)}px`;
      selection.hidden = Math.abs(end - drag.x) <= 8;
    } else if (inside(x, y)) {
      const v = levels[Math.floor(y / high * data.rows) * data.columns + Math.floor(x / w * data.columns)];
      tip.textContent = `${mhz(hz(x))} MHz at ${(y / high * data.seconds).toFixed(1)} s: ${(v / 2 - 10).toFixed(1)} dB over the noise`;
      tip.hidden = false;
      tip.style.left = `${Math.max(0, Math.min(x + left + 12, host.clientWidth - tip.offsetWidth))}px`;
      tip.style.top = `${y + top + 14}px`;
    } else tip.hidden = true;
  });
  canvas.addEventListener("pointerleave", () => { tip.hidden = true; });
  canvas.addEventListener("pointerup", (e) => {
    if (drag?.id !== e.pointerId) return;
    const start = drag.x, end = clamp(position(e)[0]);
    clearDrag();
    if (Math.abs(end - start) <= 8) return;
    const low = Math.max(1, Math.round(hz(Math.min(start, end))));
    const high = Math.round(hz(Math.max(start, end)));
    if (low < high && (low > Math.round(data.low) || high < Math.round(data.high))) onRange(low, high);
  });
  for (const event of ["pointercancel", "lostpointercapture"]) {
    canvas.addEventListener(event, (e) => { if (drag?.id === e.pointerId) clearDrag(); });
  }
  return { show, paint, scale: (from, to) => { floor = from; ceiling = to; recolour(); } };
}
