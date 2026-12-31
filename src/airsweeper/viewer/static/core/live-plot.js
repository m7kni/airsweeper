import { get } from "./api.js";
import { h } from "./dom.js";
import { mhz } from "./format.js";
import { field } from "./parts.js";
import { colours, palettes } from "./waterfall.js";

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
  const cursor = range("Spectrum cursor", 0, 0, 0);
  const low = h("span"), high = h("span"), readout = h("span", { class: "grow center" }), size = h("span");
  const meanKey = h("span", {}, " · ", h("span", {}, "Mean (dashed)"));
  const legend = h("div", { class: "small quiet" });
  const signals = h("ul", { "aria-label": "Latest sweep marks" });
  const sweep = h("details", { class: "small", hidden: true }, h("summary", {}, "Latest sweep marks"), signals);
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
  const plot = h("figure", { hidden: true },
    h("figcaption", { class: "small quiet" }, h("span", {}, "Peak (solid)"), meanKey, " · newest at the top"), canvas,
    h("div", { class: "acts num quiet small" }, low, readout, high),
    h("label", { class: "live-cursor small" }, "Spectrum cursor", cursor),
    h("div", { class: "live-ranges small" }, h("label", {}, "Zoom", zoom), h("label", {}, "Pan", pan), h("label", {}, "Passband ", size, filter)), levels, legend, sweep);
  let row, start, span, drag, marks, lookup;
  function clearOverlays() {
    lookup?.abort();
    marks = null;
    legend.textContent = "";
    signals.replaceChildren();
    sweep.open = false;
    sweep.hidden = true;
  }
  async function overlays() {
    clearOverlays();
    const { signal } = lookup = new AbortController();
    const low = Math.max(0, Math.floor(row.low_hz)), high = Math.floor(row.high_hz);
    try {
      const found = await get("/live/marks", { low, high }, signal);
      if (signal.aborted) return;
      marks = found;
      const names = found.bands.map((b) => b.name).join(", ") || "No named allocation";
      legend.textContent = `UK plan: ${names} · Latest sweep: ${found.signals.length === 100 ? "first 100" : found.signals.length} marks`;
      signals.replaceChildren(...found.signals.map(({ hz, type }) => h("li", {}, `${mhz(hz)} · ${type}`)));
      sweep.hidden = !found.signals.length;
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
  const binAt = (f) => (f - row.low_hz) * row.db.length / (row.high_hz - row.low_hz);
  function reading(f, i) {
    const mean = row.mean?.[i];
    return `${mhz(f)} · ${row.db[i]} dBFS peak${mean == null ? "" : ` · ${mean} dBFS mean`}`;
  }
  function showReading(words) {
    if (readout.textContent !== words) readout.textContent = words;
    readout.style.visibility = "";
  }
  // Keep the space during blur so a click on a control below the reading still lands.
  function hideReading() { readout.style.visibility = "hidden"; }
  function inspect() {
    if (!row) return;
    const i = cursor.valueAsNumber;
    const f = row.low_hz + i * (row.high_hz - row.low_hz) / row.db.length;
    const words = reading(Math.max(start, f), i);
    if (cursor.getAttribute("aria-valuetext") !== words) cursor.setAttribute("aria-valuetext", words);
    if (cursor === document.activeElement) showReading(words);
  }
  function viewport(centre = false) {
    clear();
    const rate = row.high_hz - row.low_hz;
    span = rate / (2 ** Number(zoom.value));
    start = row.low_hz + (rate - span) * pan.value / 1000;
    low.textContent = mhz(start);
    high.textContent = mhz(start + span);
    // Include both clipped edge bins, but not a bin that starts at the right edge.
    const first = Math.max(0, Math.floor(binAt(start)));
    const last = Math.min(row.db.length - 1, Math.ceil(binAt(start + span)) - 1);
    const selected = cursor.valueAsNumber;
    cursor.min = first;
    cursor.max = last;
    cursor.valueAsNumber = centre ? Math.ceil((first + last) / 2) : clamp(selected, first, last);
    readout.textContent = "";
    inspect();
  }
  cursor.onfocus = cursor.oninput = inspect;
  cursor.onblur = hideReading;
  zoom.oninput = () => {
    const rate = row.high_hz - row.low_hz, next = rate / (2 ** Number(zoom.value));
    pan.value = next === rate ? 500 : 1000 * (radio().hz - row.low_hz - next / 2) / (rate - next);
    viewport();
  };
  pan.oninput = () => viewport();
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
    const f = hz(xOf(event));
    if (cursor !== document.activeElement) {
      const i = clamp(Math.floor(binAt(f)), 0, row.db.length - 1);
      showReading(reading(f, i));
    }
    if (drag?.edge) {
      filter.value = Math.abs(f - drag.hz) * (side() ? 1 : 2);
      filter.oninput();
    }
  };
  canvas.onpointerleave = () => { if (cursor !== document.activeElement) hideReading(); };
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
    const resized = row?.db.length !== next.db.length;
    row = next;
    if (changed || resized) viewport(changed);
    else if (cursor === document.activeElement) inspect();
    if (changed) overlays();
    meanKey.hidden = !row.mean?.length;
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
    for (const [values, colour, dash] of [[db, "#66baff", []], [mean, "#71ebbb", [6, 4]]]) {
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
      c.setLineDash(dash);
      c.stroke();
    }
    c.setLineDash([]);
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
  function reset() {
    plot.hidden = true;
    row = drag = null;
    cursor.removeAttribute("aria-valuetext");
    readout.textContent = "";
    clearOverlays();
    clear();
  }
  return { plot, reset, paint };
}
