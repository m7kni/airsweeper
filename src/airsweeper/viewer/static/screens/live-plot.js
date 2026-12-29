import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { mhz } from "../core/format.js";
import { field } from "../core/parts.js";
import { colours, palettes } from "../core/waterfall.js";

export function socketFor(path) {
  const url = new URL(`/api/v1${path}`, location.href);
  url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
  const socket = new WebSocket(url);
  socket.binaryType = "arraybuffer";
  return socket;
}

/** One ASWF message has a 24-byte header and two unsigned dBFS planes. */
export function unpack(buffer) {
  const data = new DataView(buffer);
  const count = data.getUint16(6, true);
  const centre = Number(data.getBigUint64(12, true)), rate = data.getUint32(20, true);
  const levels = (offset) => Array.from(new Uint8Array(buffer, offset, count), (b) => b - 255);
  return { low_hz: centre - rate / 2, high_hz: centre + rate / 2, db: levels(24), mean: levels(24 + count) };
}

const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
const range = (label, min, max, value, step = 1) => h("input", { type: "range", min, max, value, step, "aria-label": label });

export function livePlot(radio, tune) {
  const canvas = h("canvas", { width: 1100, height: 330, role: "img", "aria-label": "Live spectrum and waterfall" });
  const c = canvas.getContext("2d"), { width, height } = canvas, top = 110;
  const zoom = range("Waterfall zoom", 0, 7, 0), pan = range("Waterfall pan", 0, 1000, 500);
  const filter = range("Passband Hz", 500, 20000, 12500, 100);
  const low = h("span"), high = h("span"), readout = h("span", { class: "grow center" }), size = h("span");
  const legend = h("div", { class: "small quiet" });
  const scale = { palette: "Viridis", floor: -110, ceiling: -10, contrast: 1 };
  function setScale() {
    scale.colours = colours(scale, { level_low: -255, level_step: 1 });
    canvas.getContext("2d").clearRect(0, 0, canvas.width, canvas.height);
  }
  setScale();
  const levels = h("div", { class: "live-controls controls", on: {
    change: ({ target }) => {
      scale[target.name] = target.name === "palette" ? target.value : Number(target.value);
      setScale();
    },
  } },
    field("Live palette", { name: "palette", options: palettes.map((p) => [p, p]), value: scale.palette }),
    field("Floor (dBFS)", { name: "floor", options: [-160, -130, -110, -90, -70].map((n) => [n, n]), value: scale.floor }),
    field("Ceiling (dBFS)", { name: "ceiling", options: [-60, -40, -20, -10, 0].map((n) => [n, String(n)]), value: scale.ceiling }));
  const plot = h("figure", { hidden: true }, canvas,
    h("figcaption", { class: "acts num quiet small" }, low, readout, high),
    h("div", { class: "live-ranges small" }, h("label", {}, "Zoom", zoom), h("label", {}, "Pan", pan), h("label", {}, "Passband ", size, filter)), levels, legend);
  let row, start, span, drag, marks, lookup;
  async function overlays() {
    lookup?.abort();
    marks = null;
    const { signal } = lookup = new AbortController();
    const low = Math.max(0, Math.floor(row.low_hz)), high = Math.floor(row.high_hz);
    legend.textContent = "";
    try {
      const found = await get("/live/marks", { low, high }, signal);
      if (signal.aborted) return;
      marks = found;
      const names = found.bands.map((b) => b.name).join(", ") || "No named allocation";
      legend.textContent = `UK plan: ${names} · Latest sweep: ${found.signals.length === 100 ? "first 100" : found.signals.length} marks`;
    } catch {
      if (!signal.aborted) legend.textContent = "Band and sweep marks unavailable.";
    }
  }
  const hz = (x) => Math.round(start + x * span / width);
  const pixel = (f) => width * (f - start) / span;
  const xOf = (event) => (event.clientX - canvas.getBoundingClientRect().left) * width / canvas.clientWidth;
  const side = () => ["usb", "lsb"].includes(radio().mode);
  function handles() {
    const r = radio(), w = Number(filter.value);
    return [pixel(r.hz - (r.mode === "usb" ? 0 : side() ? w : w / 2)),
      pixel(r.hz + (r.mode === "lsb" ? 0 : side() ? w : w / 2))];
  }
  function clear() { c.clearRect(0, 0, width, height); }
  function viewport() {
    clear();
    const rate = row.high_hz - row.low_hz;
    span = rate / (2 ** Number(zoom.value));
    start = row.low_hz + (rate - span) * pan.value / 1000;
    low.textContent = mhz(start);
    high.textContent = mhz(start + span);
    readout.textContent = row.mean ? "Peak and mean · newest at the top" : "Spectrum and waterfall · newest at the top";
  }
  zoom.oninput = () => {
    const rate = row.high_hz - row.low_hz, next = rate / (2 ** Number(zoom.value));
    pan.value = next === rate ? 500 : 1000 * (radio().hz - row.low_hz - next / 2) / (rate - next);
    viewport();
  };
  pan.oninput = viewport;
  filter.oninput = () => { size.textContent = `${filter.value} Hz`; };
  filter.onchange = () => tune(radio().hz, Number(filter.value));
  canvas.onpointerdown = (event) => {
    if (!row || event.button !== 0) return;
    const x = xOf(event);
    drag = { x, edge: !filter.disabled && handles().some((e) => Math.abs(x - e) <= 8), hz: radio().hz };
    canvas.setPointerCapture(event.pointerId);
  };
  canvas.onpointermove = (event) => {
    if (!row) return;
    const x = xOf(event), f = hz(x);
    const i = clamp(Math.floor((f - row.low_hz) / (row.high_hz - row.low_hz) * row.db.length), 0, row.db.length - 1);
    readout.textContent = `${(f / 1e6).toFixed(6)} MHz · ${row.db[i]} dBFS peak · ${row.mean?.[i] ?? row.db[i]} dBFS mean`;
    if (drag?.edge) {
      filter.value = Math.abs(f - drag.hz) * (side() ? 1 : 2);
      filter.oninput();
    }
  };
  canvas.onpointercancel = () => { drag = null; };
  canvas.onpointerup = (event) => {
    if (!drag) return;
    const x = xOf(event);
    if (Math.abs(x - drag.x) < 3) tune(hz(x), radio().width_hz);
    else if (drag.edge) filter.onchange();
    drag = null;
  };
  function paint(next) {
    const changed = !row || row.low_hz !== next.low_hz || row.high_hz !== next.high_hz;
    row = next;
    if (changed) { viewport(); overlays(); }
    plot.hidden = false;
    const r = radio();
    filter.disabled = r.mode === "wfm";
    filter.max = filter.disabled ? 200000 : side() || r.mode === "cw" ? 6000 : 20000;
    if (!drag && !filter.matches(":active")) filter.value = r.width_hz ?? 12500;
    filter.oninput();
    const edges = handles();
    c.drawImage(canvas, 0, top, width, height - top - 3, 0, top + 3, width, height - top - 3);
    c.clearRect(0, 0, width, top);
    const { db, mean } = row;
    const stripe = c.createImageData(width, 3);
    for (const [values, colour] of [[db, "#66baff"], [mean, "#71ebbb"]]) {
      if (!values?.length) continue;
      c.beginPath();
      for (let x = 0; x < width; x++) {
        const first = Math.floor((start - row.low_hz + x * span / width) * values.length / (row.high_hz - row.low_hz));
        const end = Math.floor((start - row.low_hz + (x + 1) * span / width) * values.length / (row.high_hz - row.low_hz));
        let power = values[first];
        for (let i = first + 1; i < end; i++) power = Math.max(power, values[i]);
        const level = (power - scale.floor) / (scale.ceiling - scale.floor);
        c.lineTo(x, top * (1 - Math.max(0, Math.min(1, level))));
        if (values === db) stripe.data.set(scale.colours[Math.max(0, Math.min(255, Math.round(power) + 255))], x * 4);
      }
      c.strokeStyle = colour;
      c.stroke();
    }
    stripe.data.copyWithin(width * 4, 0, width * 4);
    stripe.data.copyWithin(width * 8, 0, width * 4);
    c.putImageData(stripe, 0, top);
    if (r.usable_hz) {
      c.fillStyle = "#050911aa";
      c.fillRect(0, 0, pixel(r.centre_hz - r.usable_hz / 2), top + 3);
      c.fillRect(width, 0, pixel(r.centre_hz + r.usable_hz / 2) - width, top + 3);
    }
    if (marks) {
      c.fillStyle = "#ffffff88";
      for (const band of marks.bands) for (const f of [band.low, band.high]) c.fillRect(pixel(f), 0, 1, top);
      c.fillStyle = "#f9bcff";
      c.font = "13px sans-serif";
      let end = 0;
      for (const { hz, type } of marks.signals) {
        const x = pixel(hz);
        c.fillRect(x, 0, 2, 20);
        if (x >= end && x < width) { c.fillText(type, x + 4, 15); end = x + c.measureText(type).width + 10; }
      }
    }
    c.fillStyle = "#ffba4233";
    c.fillRect(edges[0], 0, edges[1] - edges[0], top);
    c.fillStyle = "#ffba42";
    for (const x of edges) c.fillRect(x - 1, 0, 2, top);
  }
  function reset() { lookup?.abort(); plot.hidden = true; row = drag = null; clear(); }
  return { plot, reset, paint };
}
